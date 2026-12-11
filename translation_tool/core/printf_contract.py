"""printf 參數契約：文字引用了哪些參數、用什麼格式、依什麼順序，以及原文與譯文是否等價。

語系檔的 printf 格式符號在遊戲端依「參數編號 → 傳入值」顯示。譯文可以為了語序改寫
編號（``%s %s`` → ``%2$s %1$s``、``%s %<s`` → ``%1$s %1$s``），但每個參數的編號與格式
描述（旗標、寬度、精度、conversion 與大小寫）必須與原文相同。這裡把兩側解析成有序的
:class:`PrintfReference`，供格式診斷（硬錯誤）、非阻擋提示、品質旗標與校對畫面的參數預覽共用。

格式描述由 ``java_format`` 依 Java Formatter 完整語法解析（一般、明確 ``n$``、相對 ``<``
三種編號寫法、所有 conversion 與日期時間後綴、``%%``、``%n``）；文字中哪些 ``%`` 是格式寫法
由 ``format_tokens.scan_text`` 決定。

局部不確定性：「50% de」的 ``% d`` 可能是 Java 的空白旗標參數，也可能是一般文字。這類寫法
不讓整段失效，而是讓後面的一般編號成為候選範圍（例如 {1, 2}）；明確編號不受影響。
兩側比較時只把「所有解讀下都成立」的差異當成硬錯誤，其餘列為「格式無法可靠解析」提示。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from functools import cached_property
from typing import Literal

from translation_tool.core.format_tokens import (
    LITERAL_PERCENT,
    FormatDialect,
    PercentItem,
    java_accepts_spec,
    scan_text,
)

ContractStatus = Literal["none", "equivalent", "mismatch", "uncertain"]
Descriptor = tuple[int, str]
# 一種解讀：(確定引用的描述集合, 模糊寫法當成參數時的描述集合)
Interpretation = tuple[frozenset[Descriptor], frozenset[Descriptor]]
_LITERAL_PERCENT_RE = re.compile(LITERAL_PERCENT)
# 模糊寫法超過這個數量時不再擴大候選範圍（候選範圍隨模糊寫法數量成長，不設上限時比對
# 成本是平方級）；候選被截斷的引用只比較格式描述，編號確定的引用仍逐一比較
MAX_AMBIGUOUS = 16
# 整體關聯檢查的上限：模糊寫法的每種取捨都要列舉，超過任一上限就不判定（只提示不確定）。
# 參數寫法數量、每一步的不同解讀數、兩側解讀的配對數
MAX_SEQUENCE = 256
MAX_INTERPRETATIONS = 64
MAX_INTERPRETATION_PAIRS = 1024
# 純整數與純字串格式（``%d`` → ``%s`` 只是格式改變，見 ``PrintfContract.conversions``）
_INTEGER = frozenset({"d"})
_STRING = frozenset({"s"})


@dataclass(frozen=True)
class PrintfReference:
    """一次參數引用：編號、格式描述（不含編號）與原始 token 位置。

    ``candidates`` 是可能的參數編號；只有一個時編號確定（``exact``）。前面有無法確定是否
    消耗參數的寫法時，一般編號會有多個候選；沒有前一個參數的相對參照（``%<s`` 在開頭）
    沒有候選，``index`` 為 0。前一個參數只來自模糊寫法的相對參照（「50% de %<s」）在某些
    解讀下沒有前一個參數，候選含 0。
    """

    index: int
    spec: str
    token: str
    start: int
    end: int
    candidates: tuple[int, ...] = ()
    conversion: str = ""

    def __post_init__(self) -> None:
        if not self.candidates and self.index:
            object.__setattr__(self, "candidates", (self.index,))
        if not self.conversion:
            object.__setattr__(self, "conversion", _conversion_of(self.spec))

    @property
    def exact(self) -> bool:
        return len(self.candidates) == 1

    @property
    def descriptor(self) -> Descriptor:
        return self.index, self.spec

    @property
    def canonical(self) -> str:
        """與寫法無關的識別（``%s``、``%1$s``、``%<s`` 指向第 1 個參數時都是 ``%1$s``）。"""
        index = str(self.index) if self.exact else "?"
        return f"%{index}${self.spec}"

    def possible(self) -> tuple[Descriptor, ...]:
        return tuple((index, self.spec) for index in self.candidates)


def _conversion_of(spec: str) -> str:
    """格式描述的 conversion（日期時間是兩個字元，``tY``）。"""
    if len(spec) >= 2 and spec[-2] in "tT":
        return spec[-2:]
    return spec[-1:] if spec else ""


@dataclass(frozen=True)
class PrintfParse:
    """一段文字的參數引用與不確定的部分。

    - ``references``：參數引用（含編號不確定的）。
    - ``ambiguous``：可能是參數、也可能是一般文字的寫法（「50% de」的 ``% d``）。
    - ``malformed``：明確是格式寫法、但 Java 不接受（``%0$s``、``%1$q``、非 ASCII 數字編號）。
    - ``invalid``：形狀像格式、Java 不接受、但也常見於一般文字的未編號寫法（``%,x``）；
      不受保護，只提示。
    - ``literals``：字面百分號與換行 ``(token, start, end)``；預覽只換這些位置。
    """

    references: tuple[PrintfReference, ...]
    ambiguous: tuple[PercentItem, ...] = ()
    malformed: tuple[PercentItem, ...] = ()
    literals: tuple[tuple[str, int, int], ...] = ()
    # 可能是參數的寫法若真的消耗參數，各自可能對應的 (編號, 格式)
    ambiguous_descriptors: frozenset[Descriptor] = frozenset()
    # 形狀像格式、但 Java 不接受且不受保護的未編號寫法（``%,x``）
    invalid: tuple[PercentItem, ...] = ()
    # 模糊寫法超過 MAX_AMBIGUOUS：編號不確定的引用候選不完整，只能比較格式描述
    saturated: bool = False
    # 掃描結果的全部 ``%`` 寫法（依出現順序）；整體關聯檢查用來重建每一種解讀
    scanned: tuple[PercentItem, ...] = ()

    @cached_property
    def sequence(self) -> tuple[tuple[str, int, str], ...]:
        """依出現順序的參數寫法 ``(寫法, 明確編號, 格式描述)``。

        寫法是 ``ambiguous``、``ordinary``、``explicit`` 或 ``relative``（只在需要列舉解讀時
        才建立，一般路徑不負擔）。
        """
        found: list[tuple[str, int, str]] = []
        for item in self.scanned:
            if item.role not in ("ambiguous", "argument"):
                continue  # 字面、換行與不合法的寫法不消耗參數
            spec = item.spec
            assert spec is not None
            if item.role == "ambiguous":
                found.append(("ambiguous", 0, spec.descriptor))
            elif spec.index_mode == "explicit":
                found.append(("explicit", spec.explicit_index or 0, spec.descriptor))
            elif spec.index_mode == "relative":
                found.append(("relative", 0, spec.descriptor))
            else:
                found.append(("ordinary", 0, spec.descriptor))
        return tuple(found)

    @cached_property
    def interpretations(self) -> frozenset[Interpretation] | None:
        """每一種解讀下的 (確定引用的描述集合, 模糊寫法當成參數時的描述集合)。

        依 Java Formatter 的規則逐一走過參數寫法：模糊寫法各自分成「一般文字」與「參數」
        兩支，參數支消耗下一個一般編號並成為前一個引用；明確編號不推進一般編號；相對參照
        沿用前一個引用（沒有前一個引用時 Java 會拋例外，這個引用不列入）。相同狀態合併，
        只列舉實際可能的解讀。模糊寫法超過上限，或寫法、解讀數超過上限時回傳 None（不判定）。
        """
        if self.saturated or len(self.sequence) > MAX_SEQUENCE:
            return None
        # 狀態：(已用的一般編號, 前一個引用的編號（0 為沒有）, 確定引用, 模糊寫法)
        states = {(0, 0, frozenset(), frozenset())}
        for mode, explicit, spec in self.sequence:
            following: set[tuple[int, int, frozenset, frozenset]] = set()
            for count, previous, required, optional in states:
                if mode == "ambiguous":
                    following.add((count, previous, required, optional))
                    descriptor = (count + 1, spec)
                    following.add(
                        (count + 1, count + 1, required, optional | {descriptor})
                    )
                    continue
                if mode == "ordinary":
                    count += 1
                    index = count
                elif mode == "explicit":
                    index = explicit
                else:
                    index = previous
                if index:
                    descriptor = (index, spec)
                    if descriptor not in required:
                        required = required | {descriptor}
                following.add((count, index or previous, required, optional))
            if len(following) > MAX_INTERPRETATIONS:
                return None
            states = following
        return frozenset((required, optional) for _c, _p, required, optional in states)

    @cached_property
    def unresolved(self) -> tuple[PrintfReference, ...]:
        """沒有前一個參數可指的相對參照（Java 執行時拋 MissingFormatArgumentException）。"""
        return tuple(item for item in self.references if not item.candidates)

    @cached_property
    def determined(self) -> bool:
        """每個參數引用的編號都確定，也沒有可能消耗參數的模糊寫法。"""
        return not self.ambiguous and all(item.exact for item in self.references)

    @property
    def reliable(self) -> bool:
        """可以完整比較與模擬：編號全部確定，也沒有 Java 不接受的寫法。"""
        return self.determined and not self.malformed and not self.invalid

    @property
    def unmistakable(self) -> bool:
        """含有明確、但 Java 不接受或無法解析的格式寫法。"""
        return bool(self.malformed or self.unresolved or self.invalid)

    @cached_property
    def counts(self) -> Counter[Descriptor]:
        """編號確定的引用：「(參數編號, 格式) → 次數」。"""
        return Counter(item.descriptor for item in self.references if item.exact)

    @cached_property
    def possible(self) -> frozenset[Descriptor]:
        """所有解讀下可能出現的 (參數編號, 格式)。"""
        found = set(self.ambiguous_descriptors)
        for item in self.references:
            found.update(item.possible())
        return frozenset(found)

    @cached_property
    def possible_specs(self) -> frozenset[str]:
        """所有解讀下可能出現的格式描述（不論編號）。"""
        return frozenset(spec for _index, spec in self.possible)

    @cached_property
    def exact_by_spec(self) -> dict[str, frozenset[int]]:
        """格式描述 → 編號確定的引用用到的參數編號。"""
        found: dict[str, set[int]] = {}
        for item in self.references:
            if item.exact:
                found.setdefault(item.spec, set()).add(item.index)
        return {spec: frozenset(indexes) for spec, indexes in found.items()}

    @cached_property
    def open_specs(self) -> frozenset[str]:
        """編號不確定的引用與模糊寫法用到的格式描述（這些描述可能出現在任何編號）。"""
        found = {item.spec for item in self.references if not item.exact}
        found.update(item.spec.descriptor for item in self.ambiguous if item.spec)
        return frozenset(found)

    @cached_property
    def by_index(self) -> dict[int, tuple[PrintfReference, ...]]:
        """依參數編號分組的引用（保留出現順序，只含編號確定的）。"""
        found: dict[int, list[PrintfReference]] = {}
        for item in self.references:
            if item.exact:
                found.setdefault(item.index, []).append(item)
        return {index: tuple(items) for index, items in found.items()}

    @cached_property
    def specs(self) -> dict[int, frozenset[str]]:
        """每個參數編號用到的格式集合（同一參數可用不同格式顯示，例如 ``%1$d (%1$05d)``）。"""
        found: dict[int, set[str]] = {}
        for index, spec in self.counts:
            found.setdefault(index, set()).add(spec)
        return {index: frozenset(items) for index, items in found.items()}

    @cached_property
    def token_layout(self) -> tuple[str, ...]:
        """格式寫法的原始 token 順序（不含模糊寫法），判斷兩側寫法是否完全相同。"""
        items = [(item.start, item.token) for item in self.references]
        items += [(item.start, item.raw) for item in self.malformed]
        items += [(start, token) for token, start, _end in self.literals]
        return tuple(token for _start, token in sorted(items))


def parse_printf(text: str, dialect: FormatDialect = "compatible") -> PrintfParse:
    """依共用掃描結果解析參數引用與編號。

    - 一般編號依出現順序遞增，明確編號（``%2$s``）不推進這個計數；相對參照（``%<s``）
      沿用前一個引用的參數（與 Java Formatter 相同）。``%%``、``%n`` 不消耗參數。
    - 可能是參數的模糊寫法之後，一般編號成為候選範圍；相對參照的候選也一併擴大。
    - 格式描述保留旗標、寬度、精度與 conversion，不忽略大小寫；旗標依固定順序排列。
    """
    items = scan_text(text or "", dialect).percent
    references: list[PrintfReference] = []
    ambiguous: list[PercentItem] = []
    malformed: list[PercentItem] = []
    invalid: list[PercentItem] = []
    literals: list[tuple[str, int, int]] = []
    ambiguous_descriptors: set[Descriptor] = set()
    low = high = 0  # 一般編號計數的可能範圍
    saturated = False
    previous: frozenset[int] = frozenset()  # 前一個引用可能的參數編號
    # 可能還沒有前一個引用（之前只有模糊寫法）：相對參照在那些解讀下沒有參數可指
    previous_may_be_missing = True
    for item in items:
        if item.role in ("literal", "newline"):
            literals.append((item.raw, item.start, item.end))
            continue
        if item.role in ("malformed", "opaque"):
            malformed.append(item)
            continue
        if item.role == "invalid":
            invalid.append(item)
            continue
        spec = item.spec
        assert spec is not None
        if item.role == "ambiguous":
            ambiguous.append(item)
            if len(ambiguous) > MAX_AMBIGUOUS:
                # 候選不再擴大，但之後的相對參照不能沿用之前確定的編號：標成不確定
                saturated = True
                previous = previous | frozenset(range(low + 1, high + 2))
                continue
            candidates = range(low + 1, high + 2)
            ambiguous_descriptors.update(
                (index, spec.descriptor) for index in candidates
            )
            previous = previous | frozenset(candidates)
            high += 1
            continue
        if spec.index_mode == "explicit":
            options: tuple[int, ...] = (spec.explicit_index or 0,)
        elif spec.index_mode == "relative":
            options = tuple(sorted(previous))
            if options and previous_may_be_missing:
                options = (0, *options)
        else:
            low += 1
            high += 1
            options = tuple(range(low, high + 1))
        if spec.index_mode != "relative":
            previous_may_be_missing = False
        if options:
            previous = frozenset(options) - {0}
        references.append(
            PrintfReference(
                index=options[0] if options else 0,
                spec=spec.descriptor,
                token=item.raw,
                start=item.start,
                end=item.end,
                candidates=options,
                conversion=spec.conversion,
            )
        )
    return PrintfParse(
        tuple(references),
        tuple(ambiguous),
        tuple(malformed),
        tuple(literals),
        frozenset(ambiguous_descriptors),
        tuple(invalid),
        saturated,
        items,
    )


def printf_arguments(text: str) -> Counter[Descriptor] | None:
    """文字引用的「(參數編號, 格式) → 次數」；無法可靠解析時回傳 ``None``。"""
    parsed = parse_printf(text)
    return parsed.counts if parsed.reliable else None


@dataclass(frozen=True)
class CountChange:
    """同一參數、同一格式描述的引用次數變動（非阻擋）。"""

    index: int
    spec: str
    source_count: int
    target_count: int

    @property
    def message(self) -> str:
        return (
            f"參數 {self.index}（%{self.spec}）的引用次數不同："
            f"原文 {self.source_count} 次、譯文 {self.target_count} 次"
        )


@dataclass(frozen=True)
class UnmatchedArgument:
    """一側有、另一側在任何解讀下都沒有的參數引用（硬錯誤）。

    ``index`` 為 None 表示這側的編號不確定（例如「50% de」之後的 ``%s``），但它可能的
    每個編號在另一側都不存在。
    """

    index: int | None
    spec: str
    references: tuple[PrintfReference, ...]

    @property
    def identifier(self) -> str:
        if self.index is None:
            return self.references[0].token
        return f"%{self.index}${self.spec}"

    @property
    def label(self) -> str:
        if self.index is None:
            return f"編號不確定的 {self.references[0].token}"
        return f"參數 {self.index} 的 %{self.spec}"


@dataclass(frozen=True)
class PrintfContract:
    """原文與譯文的參數契約比較。"""

    source: PrintfParse
    target: PrintfParse

    def _unmatched(
        self, side: PrintfParse, other: PrintfParse
    ) -> tuple[UnmatchedArgument, ...]:
        groups: dict[tuple[int | None, str], list[PrintfReference]] = {}
        for item in side.references:
            if not item.candidates or 0 in item.candidates:
                # 沒有（或在某些解讀下沒有）前一個參數的相對參照：無法證明缺少，另外提示
                continue
            if _may_match(item, side, other):
                continue
            if item.exact and item.index in self.conversions:
                continue  # 純 %d 改為純 %s：型別相容，另外提示
            key = (item.index if item.exact else None, item.spec)
            if key[0] is None:
                key = (None, item.token + f"@{item.start}")
            groups.setdefault(key, []).append(item)
        return tuple(
            UnmatchedArgument(
                index if index is not None else None,
                refs[0].spec,
                tuple(refs),
            )
            for (index, _spec), refs in sorted(
                groups.items(), key=lambda pair: pair[1][0].start
            )
        )

    @cached_property
    def conversions(self) -> frozenset[int]:
        """原文只以純 ``%d``、譯文只以純 ``%s`` 引用的參數編號（非阻擋的格式改變）。

        ``%s`` 接受任何參數，Java Formatter 與 Minecraft translatable 都不會因此失敗；但數字
        不再依地區格式化，所以列為提示而不是等價。只在兩側編號都確定時判定，逐一參數比較：
        同一參數在任一側還有其他格式、或譯文少了別的參數時，那些差異照常回報。
        反向（``%s`` → ``%d``）、帶旗標寬度精度（``%,d``、``%5d``）與其他 conversion 不放寬。
        """
        if not any(item.spec == "d" for item in self.source.references):
            return frozenset()  # 快速路徑：大多數文字沒有純 %d
        if not self.comparable:
            return frozenset()
        target = self.target.specs
        return frozenset(
            index
            for index, specs in self.source.specs.items()
            if specs == _INTEGER and target.get(index) == _STRING
        )

    def _source_descriptor(self, item: PrintfReference) -> Descriptor:
        """原文引用在比較時的描述：參數格式改為 ``%s`` 的參數視為 ``s``。"""
        if item.exact and item.index in self.conversions:
            return item.index, "s"
        return item.descriptor

    @cached_property
    def _source_specs(self) -> dict[int, frozenset[str]]:
        specs = self.source.specs
        if not self.conversions:
            return specs
        return {
            index: _STRING if index in self.conversions else items
            for index, items in specs.items()
        }

    @cached_property
    def _source_counts(self) -> Counter[Descriptor]:
        if not self.conversions:
            return self.source.counts
        return Counter(
            self._source_descriptor(item)
            for item in self.source.references
            if item.exact
        )

    @property
    def conversion_note(self) -> str:
        if not self.conversions:
            return ""
        labels = "、".join(f"參數 {index}" for index in sorted(self.conversions))
        return (
            f"{labels} 的格式由 %d 改為 %s：遊戲照常顯示，但數字不再依地區格式化；"
            "沒有特別理由時請保留原文的 %d"
        )

    @cached_property
    def missing(self) -> tuple[UnmatchedArgument, ...]:
        """原文有、譯文在任何解讀下都沒有的參數引用。"""
        return self._unmatched(self.source, self.target)

    @cached_property
    def extra(self) -> tuple[UnmatchedArgument, ...]:
        """譯文有、原文在任何解讀下都沒有的參數引用。"""
        return self._unmatched(self.target, self.source)

    @cached_property
    def same_layout(self) -> bool:
        """兩側的格式寫法逐一相同，也都沒有模糊寫法（Java 會以相同方式解讀）。"""
        return (
            not self.source.ambiguous
            and not self.target.ambiguous
            and self.source.token_layout == self.target.token_layout
        )

    @cached_property
    def status(self) -> ContractStatus:
        has_references = bool(self.source.references or self.target.references)
        if self.missing or self.extra or self.inconsistent:
            return "mismatch"
        if self.source.determined and self.target.determined:
            if not has_references:
                return "uncertain" if self._source_problem else "none"
            if self._source_specs != self.target.specs:
                return "mismatch"
            return "uncertain" if self._source_problem else "equivalent"
        if self.same_layout and has_references:
            return "uncertain" if self._source_problem else "equivalent"
        unmistakable = self.source.unmistakable or self.target.unmistakable
        return "uncertain" if has_references or unmistakable else "none"

    @cached_property
    def inconsistent(self) -> bool:
        """有模糊寫法時，可證明兩側不存在任何一致的參數解讀（硬錯誤）。

        逐一引用的比較（``missing``／``extra``）把各候選當成獨立；但同一個模糊寫法是否消耗
        參數，會同時改變後面所有一般編號與相對參照。這裡列舉兩側實際可能的解讀，任一組解讀
        相容就不是錯誤。相容的定義與逐一比較相同：一側每個確定引用的 (編號, 格式) 都出現在
        另一側（確定引用或當成參數的模糊寫法）；模糊寫法本身是否保留不要求，次數不比較。

        逐一比較已找到差異、兩側都沒有模糊寫法，或超過列舉上限時回傳 False（不另外判定）。
        沒有模糊寫法時兩側各只有一種解讀，就是確定引用的集合，逐一比較已涵蓋。
        """
        if not (self.source.ambiguous or self.target.ambiguous):
            return False
        if self.missing or self.extra:
            return False
        sources = self.source.interpretations
        targets = self.target.interpretations
        if sources is None or targets is None:
            return False
        if len(sources) * len(targets) > MAX_INTERPRETATION_PAIRS:
            return False
        return not any(
            source_required <= target_required | target_optional
            and target_required <= source_required | source_optional
            for source_required, source_optional in sources
            for target_required, target_optional in targets
        )

    @property
    def inconsistent_note(self) -> str:
        if not self.inconsistent:
            return ""
        samples = "、".join(
            dict.fromkeys(
                item.raw for item in (*self.source.ambiguous, *self.target.ambiguous)
            )
        )
        return (
            f"參數編號在任何解讀下都對不上原文（已考慮「{samples}」是參數或一般文字的"
            "所有情況）：請依原文參數的出現順序改用明確編號（%1$s、%2$d）並保留原格式"
        )

    @property
    def _source_problem(self) -> bool:
        return bool(
            self.source.malformed or self.source.unresolved or self.source.invalid
        )

    @property
    def equivalent(self) -> bool:
        """編號與格式描述可證明相同（原文含 Java 不接受的寫法時另有提示，但仍可放寬）。"""
        if self.status == "equivalent":
            return True
        return (
            self.status == "uncertain"
            and self._source_problem
            and (
                self.same_layout
                or (
                    self.source.determined
                    and self.target.determined
                    and self._source_specs == self.target.specs
                )
            )
        )

    @cached_property
    def comparable(self) -> bool:
        """兩側的編號都確定，可以比較次數與順序。"""
        return self.source.determined and self.target.determined

    @cached_property
    def count_changes(self) -> tuple[CountChange, ...]:
        """兩側都有的格式描述、引用次數不同（非阻擋；完全消失的描述是硬錯誤，不在這裡）。"""
        if not self.comparable:
            return ()
        before, after = self._source_counts, self.target.counts
        return tuple(
            CountChange(index, spec, before[(index, spec)], after[(index, spec)])
            for index, spec in sorted(set(before) & set(after))
            if before[(index, spec)] != after[(index, spec)]
        )

    @cached_property
    def reordered(self) -> bool:
        """引用順序改變（可與次數變動同時成立）。

        次數完全相同時比較完整的引用順序；次數不同時比較兩側共同格式描述「第一次出現」
        的先後（``%1$s %2$s %1$s`` → ``%2$s %1$s`` 是換序；``%1$s %2$s`` →
        ``%1$s %1$s %2$s`` 只是多引用一次，不是換序）。
        """
        if not self.comparable:
            return False
        if self.conversions:
            before = [self._source_descriptor(item) for item in self.source.references]
        else:
            before = [item.descriptor for item in self.source.references]
        after = [item.descriptor for item in self.target.references]
        if self._source_counts == self.target.counts:
            return before != after
        common = set(self._source_counts) & set(self.target.counts)
        return _first_occurrences(before, common) != _first_occurrences(after, common)

    @property
    def has_ambiguity(self) -> bool:
        """任一側的參數編號不確定（有模糊寫法或候選不只一個的引用）。

        與 ``has_uncertainty`` 不同：Java 不接受的寫法（malformed／invalid）不算，
        那些是可證明的問題，不能因此放寬寫法差異。
        """
        return not (self.source.determined and self.target.determined)

    @property
    def has_uncertainty(self) -> bool:
        """有需要人工確認的不確定處（可與硬錯誤同時成立）。"""
        if self.status == "uncertain":
            return True
        target = self.target
        if (
            target.malformed
            or target.unresolved
            or target.invalid
            or self._source_problem
        ):
            return True
        if self.source.ambiguous or self.target.ambiguous:
            return bool(self.source.references or self.target.references)
        return False

    @property
    def order_note(self) -> str:
        if not self.reordered:
            return ""
        before = " ".join(item.canonical for item in self.source.references)
        after = " ".join(item.canonical for item in self.target.references)
        return f"參數引用順序與原文不同（原文 {before}；譯文 {after}），請確認語意對應"

    @property
    def uncertain_note(self) -> str:
        if not self.has_uncertainty:
            return ""
        notes: list[str] = []
        if self.source.ambiguous or self.target.ambiguous:
            samples = "、".join(
                dict.fromkeys(
                    item.raw
                    for item in (*self.source.ambiguous, *self.target.ambiguous)
                )
            )
            notes.append(
                f"「{samples}」可能是參數也可能是一般文字，之後的參數編號無法完全核對"
            )
        problems = [item.raw for item in (*self.source.malformed, *self.source.invalid)]
        problems += [item.token for item in self.source.unresolved]
        if problems:
            notes.append(
                f"原文含 Java 不接受的格式寫法（{'、'.join(dict.fromkeys(problems))}），"
                "譯文照原樣保留即可，不需修正"
            )
        target_problems = [item.token for item in self.target.unresolved]
        target_problems += [
            item.raw for item in (*self.target.malformed, *self.target.invalid)
        ]
        if target_problems and not problems:
            notes.append(
                f"譯文含 Java 不接受的格式寫法（{'、'.join(dict.fromkeys(target_problems))}）"
            )
        return "；".join(notes) or "含無法可靠解析的格式寫法，參數編號與順序未核對"


def _may_match(item: PrintfReference, side: PrintfParse, other: PrintfParse) -> bool:
    """``item`` 在某種解讀下可能對應到 ``other`` 的引用（不能證明不存在）。

    模糊寫法超過上限（``saturated``）的一側，編號不確定的引用候選被截斷：只能比較格式描述，
    不能比較編號；編號確定的引用不受影響，仍逐一比較。
    """
    truncated = side.saturated and not item.exact
    if other.saturated:
        if item.spec in other.open_specs:
            return True
        exact = other.exact_by_spec.get(item.spec, frozenset())
        return bool(exact) if truncated else any(i in exact for i in item.candidates)
    if truncated:
        return item.spec in other.possible_specs
    return any(descriptor in other.possible for descriptor in item.possible())


def _first_occurrences(
    sequence: list[Descriptor], common: set[Descriptor]
) -> list[Descriptor]:
    seen: set[Descriptor] = set()
    order: list[Descriptor] = []
    for item in sequence:
        if item in common and item not in seen:
            seen.add(item)
            order.append(item)
    return order


def compare_printf_contract(
    source: str, translated: str, *, dialect: FormatDialect = "compatible"
) -> PrintfContract:
    return PrintfContract(
        parse_printf(source, dialect), parse_printf(translated, dialect)
    )


# ---------- 校對畫面用的模擬預覽（不執行任何文字，只做有限的格式化） ----------

_PREVIEW_SPEC = re.compile(r"([-#+0,(]*)([0-9]*)(?:\.([0-9]+))?([sdfxXeEgGcb])")
# 預覽的寬度與精度上限：來自語系檔的數字可能很大，超過就不模擬、顯示原 token
_PREVIEW_MAX_WIDTH = 200


def _preview_dimension(digits: str | None) -> int | None:
    """寬度或精度的數值；超過預覽上限（位數過多時在轉整數前就擋下）回傳 None。"""
    digits = digits or "0"
    if len(digits) > len(str(_PREVIEW_MAX_WIDTH)):
        return None
    value = int(digits)
    return value if value <= _PREVIEW_MAX_WIDTH else None


def default_sample_value(conversions: Iterable[str], index: int) -> str | int | float:
    """同一參數所有 conversion 都能用的模擬值（傳入單一 conversion 字串亦可）。

    有整數格式時用整數 42（``%s``、``%b``、``%c`` 也接受）；有浮點數格式時用 12.34；
    只有 ``%c`` 時用 "A"；只有 ``%b`` 時用 true；其餘用字串「參數 N」。
    整數與浮點數格式同時出現時沒有 Java 能接受的值，取整數（預覽會說明無法模擬）。
    """
    found = set(conversions)
    if found & set("dxX"):
        return 42
    if found & set("feEgG"):
        return 12.34
    if "c" in found:
        return "A"
    if found and found <= {"b"}:
        return True
    return f"參數 {index}"


def _character(value: str | float | bool) -> str:
    """``%c``：整數是 Unicode 碼位（Java 的行為），字串必須是單一字元。"""
    if isinstance(value, str):
        if len(value) != 1:
            raise ValueError("%c 需要單一字元")
        return value
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("%c 只接受字元或整數碼位")
    if 0xD800 <= value <= 0xDFFF:
        # 單獨的代理碼位不是完整字元（Java 拋 IllegalFormatCodePointException），也無法傳給介面
        raise ValueError("%c 不接受代理碼位")
    return chr(value)  # 超出碼位範圍時 chr 拋 ValueError／OverflowError


def _format_text(
    conversion: str,
    value: str | float | bool,
    flags: str,
    width: str,
    precision: str | None,
) -> str:
    """字串類 conversion（``s``、``b``、``c``）：依寬度對齊、精度截斷。"""
    if conversion == "b":
        # Java：Boolean 依其值，其他非 null 值（包含數字 0）一律是 true
        text = ("true" if value else "false") if isinstance(value, bool) else "true"
    elif conversion == "c":
        text = _character(value)
    else:
        text = str(value).lower() if isinstance(value, bool) else str(value)
    if precision is not None:
        text = _java_prefix(text, int(precision))  # Java 對 %s、%b 先截斷再補寬度
    return _pad(text, width, flags)


def _java_length(text: str) -> int:
    """Java 字串長度（UTF-16 code unit；表情符號等補充平面字元算 2）。"""
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def _java_prefix(text: str, units: int) -> str:
    """Java ``substring(0, units)``；會把補充平面字元切成半個時不模擬（ValueError）。"""
    taken = 0
    for position, ch in enumerate(text):
        size = 2 if ord(ch) > 0xFFFF else 1
        if taken + size > units:
            if taken < units:
                raise ValueError("精度會切開補充平面字元")
            return text[:position]
        taken += size
    return text


def _pad(text: str, width: str, flags: str) -> str:
    """Java 的寬度規則（依 UTF-16 長度）：``-`` 靠左；``0`` 在正負號之後補 0（補位不加千分位）。"""
    missing = int(width or 0) - _java_length(text)
    if missing <= 0:
        return text
    if "-" in flags:
        return text + " " * missing
    if "0" in flags:
        sign = text[:1] if text[:1] in "+-" else ""
        return sign + "0" * missing + text[len(sign) :]
    return " " * missing + text


def _format_integer(conversion: str, value: str | float | bool, flags: str) -> str:
    """``d x X``：只接受整數；``x`` 對負數以 Java Integer（32 位元）或 Long（64 位元）補數顯示。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("整數格式只接受整數（Java 不接受浮點數或字串）")
    if conversion == "d":
        text = format(value, ",d" if "," in flags else "d")
        return f"+{text}" if "+" in flags and value >= 0 else text
    for bits in (32, 64):
        if -(2 ** (bits - 1)) <= value < 2 ** (bits - 1):
            return format(value % (2**bits), conversion)
    raise ValueError("超出 Long 範圍")


def _format_decimal(
    conversion: str, value: str | float | bool, flags: str, precision: str | None
) -> str:
    """``f e E``：只接受浮點數；Java 以 HALF_UP 進位、指數至少兩位數。"""
    if not isinstance(value, float):
        raise TypeError("浮點數格式只接受浮點數（Java 不接受 Integer 或字串）")
    number = Decimal(repr(value))
    if not number.is_finite():
        raise ValueError("無限大或 NaN 不模擬")
    digits = int(precision) if precision is not None else 6
    with localcontext() as context:
        context.rounding = ROUND_HALF_UP
        if conversion == "f":
            text = format(number, f"{',' if ',' in flags else ''}.{digits}f")
        elif number.is_zero():
            mantissa = "0." + "0" * digits if digits else "0"
            text = f"{'-' if number.is_signed() else ''}{mantissa}e+00"
        else:
            text = format(number, f".{digits}e")
            text = re.sub(r"e([+-])(\d)$", r"e\g<1>0\2", text)
    if conversion == "E":
        text = text.upper()
    return f"+{text}" if "+" in flags and not text.startswith("-") else text


def _java_accepts(
    flags: str, width: str, precision: str | None, conversion: str
) -> bool:
    """Java 接受、且預覽實作得出來的寫法（``#``、``(`` 旗標與 ``%g`` 不模擬）。"""
    if "#" in flags or "(" in flags or conversion in "gG":
        return False
    return java_accepts_spec(flags, width or None, precision, conversion)


def _format_one(spec: str, value: str | float | bool) -> str | None:
    """依 Java Formatter 規則模擬一個 printf 參數；不支援、型別不符或超出上限時回傳 None。"""
    match = _PREVIEW_SPEC.fullmatch(spec)
    if match is None:
        return None
    flags, width, precision, conversion = match.groups()
    if _preview_dimension(width) is None or _preview_dimension(precision) is None:
        return None
    if not _java_accepts(flags, width, precision, conversion):
        return None
    try:
        if conversion in "sSbc":
            return _format_text(conversion, value, flags, width, precision)
        if conversion in "dxX":
            return _pad(_format_integer(conversion, value, flags), width, flags)
        return _pad(_format_decimal(conversion, value, flags, precision), width, flags)
    except (TypeError, ValueError, OverflowError):
        return None  # 型別不符、碼位超出範圍、inf／nan


@dataclass(frozen=True)
class PrintfPreview:
    """模擬參數代入後的顯示文字；``text`` 為 None 時 ``reason`` 說明無法模擬的原因。"""

    text: str | None
    reason: str = ""


def simulate_printf(
    text: str, parsed: PrintfParse, values: Mapping[int, str | int | float | bool]
) -> PrintfPreview:
    """把模擬值代入 ``parsed`` 的參數引用（``parsed`` 必須來自同一段 ``text``）。

    只替換已解析的參數與字面百分號，其他文字原樣保留；不使用 eval，也不執行文字內容。
    """
    if not parsed.reliable:
        return PrintfPreview(None, "含無法可靠解析的格式寫法，不模擬")
    pieces: list[str] = []
    position = 0
    references = {item.start: item for item in parsed.references}
    # 只換解析時採用的位置（手冊行內程式碼等被排除的範例文字原樣保留）
    spans = sorted(
        [(item.token, item.start, item.end) for item in parsed.references]
        + list(parsed.literals),
        key=lambda span: span[1],
    )
    for token, start, end in spans:
        reference = references.get(start)
        if reference is not None:
            value = values.get(reference.index)
            if value is None:
                conversions = {
                    item.conversion for item in parsed.by_index[reference.index]
                }
                value = default_sample_value(conversions, reference.index)
            rendered = _format_one(reference.spec, value)
            if rendered is None:
                return PrintfPreview(None, f"{token} 的格式無法模擬")
            pieces += [text[position:start], rendered]
            position = end
        elif token.endswith("n") and token.startswith("%"):
            pieces += [text[position:start], "\n"]  # %n：Java 輸出換行
            position = end
        elif _LITERAL_PERCENT_RE.fullmatch(token):
            width = re.sub(r"^%(?:[0-9]+\$)?|%$", "", token)
            if _preview_dimension(width.lstrip("-")) is None:
                return PrintfPreview(None, f"{token} 的寬度過大，不模擬")
            align = "<" if width.startswith("-") else ">"
            pieces += [text[position:start], format("%", f"{align}{width.lstrip('-')}")]
            position = end
    pieces.append(text[position:])
    return PrintfPreview("".join(pieces))


__all__ = [
    "ContractStatus",
    "CountChange",
    "PrintfContract",
    "PrintfParse",
    "PrintfPreview",
    "PrintfReference",
    "UnmatchedArgument",
    "compare_printf_contract",
    "default_sample_value",
    "parse_printf",
    "printf_arguments",
    "simulate_printf",
]
