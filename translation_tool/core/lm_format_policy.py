"""共用的 LM 格式契約、payload 建構與結構種類判斷。"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable
from typing import Any

from translation_tool.core.format_diagnostics import (
    markdown_link_targets,
    runtime_printf_text,
)
from translation_tool.core.format_tokens import FormatDialect
from translation_tool.core.guide_format import format_spec
from translation_tool.core.printf_contract import parse_printf
from translation_tool.core.text_component import COMPONENT_PATH_MARK

# These are stable DB wire values.  Keep this low-level policy module free of
# ``translation_db`` imports: that package eagerly imports its repository and
# quality modules, which would create a cycle through the shared LM budget.
KIND_LANG = "lang"
KIND_KUBEJS_LANG = "kubejs_lang"
KIND_GUIDE = "guide"
KIND_PATCHOULI = "patchouli"
KIND_FTB_QUESTS = "ftb_quests"
KIND_FTB_QUEST_LANG = "ftb_quest_lang"
STRUCTURED_KINDS = frozenset(
    {KIND_GUIDE, KIND_PATCHOULI, KIND_FTB_QUESTS, KIND_FTB_QUEST_LANG}
)
# 模組 jar 與 KubeJS 的語言檔：鍵是「類別.模組.名稱」，看得出用途
LANG_KINDS = (KIND_LANG, KIND_KUBEJS_LANG)
# 去掉前後空白後不超過這個字數的語言檔原文是縮寫或拼句片段（``min``、``N``、`` to``）。
# 固定值，不隨掃描設定變動。
KEY_CONTEXT_MAX_CHARS = 3
# 命名遊戲內容的鍵類別 → 用途：同一個模組裡同類別的同名內容是同一個名稱。
# 其他類別（介面、提示、設定…）的同一個單詞常有不同意思，只認同一個鍵。
# 用途加上角括號，不會與名稱恰好是 ``object`` 的鍵混淆。
NAME_USAGES = {
    "block": "<object>",
    "item": "<object>",
    "fluid": "<fluid>",
    "entity": "<entity>",
    "effect": "<effect>",
    "enchantment": "<enchantment>",
    "biome": "<biome>",
}
# 判斷時視為空白的字元；SQL 版本（範圍估算）也只認這幾個，兩邊分組才會一致
KEY_CONTEXT_SPACES = " \t\n\r"

# These are the exact legacy lines emitted by the previous config schema.  The
# normalizer is intentionally line-scoped so a user's larger custom paragraph
# is never rewritten just because it contains similar wording.
# 「不確定就原樣回傳」與術語指令「不要因為不確定就整筆原樣回傳」互相矛盾，會讓模型留下英文，
# 使用者設定檔中存的舊預設也一併移除。
_LEGACY_FORMAT_RULES = frozenset(
    {
        "保留每筆 value 原有的實際換行數量；可依譯文語意調整換行位置，但不可新增或刪除實際換行",
        "字面上的反斜線+n（\\n）必須原樣保留，不可轉成實際換行；實際換行也不可改成字面上的反斜線+n。",
        "如果你不確定如何翻譯，請原樣回傳 value",
    }
)
_LEGACY_RULE_PREFIX = re.compile(r"^(?:(?:[-*+]\s+)|(?:\d+[.)]\s+))?(.*)$")

FORMAT_POLICY_PROMPT = r"""以下格式契約優先於前文任何互相衝突的換行或格式規則。
【格式契約（程式驗證的硬性規則）】
- 空白行、段落分隔、<br>、文字形式的 \n、Markdown 標題／清單／引用必須保留。
- 同一段落內、沒有空白行或顯式硬換行的英文排版折行，可以依繁體中文語意自然重排。
- 不可自行新增大量換行，也不可刪除或合併硬結構。
- 不可把實際換行轉成文字形式的 \n，也不可把文字形式的 \n 轉成實際換行。
- 只回傳結構化 JSON，不要輸出說明文字。
"""

LINK_TAG_FORMAT_POLICY_PROMPT = r"""【link 標籤契約】
- <link;分類;顯示文字> 與 <link;分類;顯示文字;start> 只有「顯示文字」要翻譯；link、分類、start 與欄位之間的分號必須原樣保留，顯示文字本身的內容與標點可以翻譯。
"""

MARKDOWN_LINK_FORMAT_POLICY_PROMPT = r"""【方括號連結契約（程式驗證的硬性規則）】
- [文字](目標) 只翻譯方括號內的文字；圓括號內的目標（頁面、物品、網址）必須原樣保留，也不可改寫成其他標籤。
- [#](顏色碼) 與 [#]() 是成對的顏色標記，必須原樣保留在對應的詞語前後。
"""

PRINTF_FORMAT_POLICY_PROMPT = r"""【printf 參數契約（程式驗證的硬性規則）】
- 未編號的參數依出現順序對應第 1、2、3… 個參數；%2$s 指定第 2 個參數；%<s 沿用前一個參數。
- 每個參數的格式描述必須與原文相同：旗標、寬度、精度、conversion 與大小寫都不能改（%5.2f 不能寫成 %f，%,d 不能寫成 %d，%S 不能寫成 %s）。
- 中文語序需要調換參數時，改用明確編號並保留原格式，例如 Crafted %s in %s → 已在 %2$s 內合成 %1$s；不可只交換未編號的寫法（%s %d → %d %s 會讓參數型別對調）。
- 不可刪除原文的任何參數，也不可新增原文沒有的參數編號；%%（字面百分號）與 %n（換行）的數量要保留。
- 原文的一般百分比文字（如 50% 機率）照常翻譯。
"""

STRUCTURED_FORMAT_POLICY_PROMPT = r"""【Guide/Patchouli 結構補充契約】
- 空白行、段落分隔、<br>、文字形式的 \n、Markdown 標題／清單／引用與 Patchouli 元件結構必須保留（文字開頭與結尾的空行不計）。
- <ItemLink ... /> 的標籤名稱、屬性名稱、id、冒號、括號與斜線必須原樣保留。
- <link;分類;顯示文字> 與 <link;分類;顯示文字;start> 的「顯示文字」要翻譯；其餘欄位（link、分類、start）與欄位之間的分號必須原樣保留，顯示文字本身的內容與標點可以翻譯。
- 除 <link> 的顯示文字外，只翻譯 Patchouli 標籤以外的人類語言文字。
"""

FTB_FORMAT_POLICY_PROMPT = r"""【FTB Quests 結構補充契約】
- 每個任務／語系 description slot 是獨立項目；不可合併、拆分或重新排序陣列元素。
- ``{@pagebreak}``、``{image:...}``、``{translation.key}``、資源 ID 與其他 FTB 結構標記必須原樣保留。
- ``{translation.key}`` 是語言鍵引用，不可當成人類語言翻譯；JSON Component 的 translate／with／樣式欄位也必須保留。
- 不確定的 Rich Text、Component 或動態內容應保留原文並標記待處理，不可猜測改寫。
"""

PATCHOULI_SEMANTIC_FORMAT_POLICY_PROMPT = r"""【Patchouli 語意換行契約】
- 先將原文中位於句子或詞語中間的排版折行視為同一段落內容，翻譯時必須合併，不可在對應的中文詞語或短語中間換行。
- 原文若在完整句子結束處已有換行，可以保留該換行；原文若沒有在句子結束處換行，不要自行新增換行。
- 換行只能放在完整句子、完整段落或其他明確硬格式邊界，不得依固定字數、英文原始欄寬或模型輸出長度切行。
- 每一行都必須是完整的繁體中文語意單位。
- 禁止出現「了解\n這個」、「護甲和\n武器」這類詞語或短語中間斷行。
- 保留空白行、段落分隔、Markdown 結構、Patchouli 元件、<br> 與其他硬格式。
- 不要為了湊足英文原文的行數新增換行。
"""

LANG_KEY_CONTEXT_PROMPT = r"""【lang 鍵值參考】
- 項目帶有 key 欄位時，那是語言檔的鍵，只用來判斷單詞或縮寫在遊戲中的意思（例如 gui.duration.min 的 min 是「分鐘」，gui.limit.min 的 min 是「最小值」）。
- key 不是要翻譯的內容：不要翻譯、改寫或輸出 key，回傳格式不變。
"""

LANG_SEMANTIC_FORMAT_POLICY_PROMPT = r"""【lang 語意換行契約】
- 先將原文中位於句子或詞語中間的排版折行視為同一段落內容；在保留 lang value 實際換行數量的前提下調整換行位置，不可在對應的中文詞語或短語中間換行。
- 原文若在完整句子結束處已有換行，可以保留該換行；原文若沒有在句子結束處換行，不要自行新增換行。
- 換行只能放在完整句子、完整段落或其他明確硬格式邊界，不得依固定字數、英文原始欄寬或模型輸出長度切行。
- 每一行都必須是完整的繁體中文語意單位。
- 禁止出現「了解\n這個」、「護甲和\n武器」這類詞語或短語中間斷行。
- 保留空白行、段落分隔、文字形式的 \n、格式符號與其他硬格式。
- 不要為了湊足英文原文的行數新增換行。
"""


def normalize_legacy_prompt(prompt: str) -> str:
    """從設定提示詞移除精確匹配、與程式附加契約衝突的舊版規則。"""
    if not isinstance(prompt, str) or not prompt:
        return prompt

    kept: list[str] = []
    changed = False
    for line in prompt.splitlines(keepends=True):
        content = line.rstrip("\r\n").strip()
        match = _LEGACY_RULE_PREFIX.fullmatch(content)
        if match and match.group(1).strip() in _LEGACY_FORMAT_RULES:
            changed = True
            continue
        kept.append(line)
    if not changed:
        return prompt
    return "".join(kept).strip()


def structured_kind(kind: object) -> bool:
    """判斷資料種類是否具有 Markdown 或 Patchouli 的硬性結構。"""
    return str(kind or "") in STRUCTURED_KINDS


def _link_policies(items: list[dict[str, Any]]) -> list[str]:
    """這一批真的出現的連結寫法才說明，避免模型把一種連結改寫成另一種。"""
    sources = [_source_of(item) for item in items]
    return [
        policy
        for marker, policy in (
            ("<link;", LINK_TAG_FORMAT_POLICY_PROMPT),
            ("](", MARKDOWN_LINK_FORMAT_POLICY_PROMPT),
        )
        if any(marker in source for source in sources)
    ]


def format_policy_for_items(
    items: Iterable[dict[str, Any]], *, profile: str | None = None
) -> str:
    """回傳共用及依資料種類套用的語意格式規則。"""
    values = list(items)
    kinds = {kind_for_item(item) for item in values}
    normalized_profile = str(profile or "").lower()
    has_guide_route = any(kind in {KIND_GUIDE, KIND_PATCHOULI} for kind in kinds) or (
        not any(kind is not None for kind in kinds)
        and normalized_profile in {"md", "patch"}
    )
    has_ftb_route = any(
        kind in {KIND_FTB_QUESTS, KIND_FTB_QUEST_LANG} for kind in kinds
    )
    has_lang_route = any(kind in {KIND_LANG, KIND_KUBEJS_LANG} for kind in kinds) or (
        normalized_profile in {KIND_LANG, KIND_KUBEJS_LANG}
    )

    sections = [FORMAT_POLICY_PROMPT]
    sections.extend(_link_policies(values))
    if any(_has_printf(item) for item in values):
        sections.append(PRINTF_FORMAT_POLICY_PROMPT)
    if has_guide_route:
        sections.extend(
            [STRUCTURED_FORMAT_POLICY_PROMPT, PATCHOULI_SEMANTIC_FORMAT_POLICY_PROMPT]
        )
    if has_ftb_route:
        sections.append(FTB_FORMAT_POLICY_PROMPT)
    if has_lang_route:
        sections.append(LANG_SEMANTIC_FORMAT_POLICY_PROMPT)
    if any(_key_context(item) for item in values):
        sections.append(LANG_KEY_CONTEXT_PROMPT)
    return "\n".join(sections)


def needs_key_context(kind: str | None, text: object) -> bool:
    """語言檔中不含空白的原文（單詞、縮寫）意思取決於用途，要看鍵才能判斷。"""
    if kind not in LANG_KINDS or not isinstance(text, str):
        return False
    core = text.strip(KEY_CONTEXT_SPACES)
    return bool(core) and not any(ch in KEY_CONTEXT_SPACES for ch in core)


def usage_key(kind: str | None, text: object, key: object) -> str | None:
    """原文的用途：用途不同的相同原文不共用譯文（``Lead`` 可以是鉛，也可以是領先）。

    - 不取決於用途的原文（句子、片語、語言檔以外的類型）回傳空字串，可以跨鍵共用；
    - 鍵的類別是遊戲內容名稱（``NAME_USAGES``）時以類別為用途，同一個模組的方塊與物品
      同名時仍共用（``Tin`` 錫）；
    - 其他單詞與縮寫（介面、提示、設定…的 ``min``、``N``）的用途就是鍵本身；
    - 任務文字元件拆成的片段（鍵裡有 ``@json:``）要接在同一句話裡才有意思，用途就是鍵本身；
    - 需要鍵卻沒有鍵時回傳 None：無法判斷用途，不可共用。

    SQL 版本是 ``translation_db.sql_helpers.usage_key_sql``，兩邊必須一致。
    """
    if kind == KIND_FTB_QUESTS and COMPONENT_PATH_MARK in str(key):
        return str(key)
    if not needs_key_context(kind, text):
        return ""
    if not isinstance(key, str) or not key:
        return None
    category, dot, _rest = key.partition(".")
    return NAME_USAGES.get(category, key) if dot else key


def _fragment_edges(item: dict[str, Any], source: object) -> tuple[str, str] | None:
    """語言檔中帶前後空白的單字片段（`` and ``、`` nand ``、``\u00a0N\u00a0``）的前後空白。

    只看條目本身的原文，不看目前的短字串設定：掃描時補回、資料庫存的是保留空白的寫法，
    之後調整設定也一樣補回。前後空白以 Unicode 空白判斷（與掃描匯入、資料庫查詢一致）；
    中間沒有空白、且很短（``KEY_CONTEXT_MAX_CHARS``）或整段是字母數字的才算片段；掃描補回的
    時間格式（``is_duration_value``）也算。
    """
    if kind_for_item(item) not in LANG_KINDS or not isinstance(source, str):
        return None
    core = source.strip()
    if not core or core == source:
        return None
    # 掃描補回的時間格式（`` %1$ss ``、`` %s s ``）也是串接用的片段
    from translation_tool.translation_db.lang_short_text_rescue import (
        is_duration_value,
    )

    if not is_duration_value(core) and (
        any(ch.isspace() for ch in core)
        or (len(core) > KEY_CONTEXT_MAX_CHARS and not core.isalnum())
    ):
        return None
    return source[: len(source) - len(source.lstrip())], source[len(source.rstrip()) :]


def lang_fragment_edges(source: object) -> tuple[str, str] | None:
    """語言檔原文是帶前後空白的片段時回傳前後空白（規則同 ``_fragment_edges``），否則 None。"""
    return _fragment_edges({"_kind": KIND_LANG}, source)


_AMPERSAND_CODE_RE = re.compile(r"&([0-9a-fk-or])")
_SECTION_CODE_RE = re.compile(r"§([0-9a-fk-or])")


def restore_marker_style(source: str, translated: str) -> str:
    r"""把模型換了寫法、但可以確定原樣的格式記號改回來。

    原文只有文字形式的 ``\n``、譯文全變成同樣數量的實際換行，而且沒有哪一行變成空的（漏譯）時
    改回文字形式；原文只用 ``&`` 色碼、
    譯文全改用 ``§`` 且順序完全相同時改回 ``&``。數量或順序對不上就不動，交給格式檢查處理。
    """
    literal = source.count("\\n")
    lines = translated.replace("\r\n", "\n")
    if (
        literal
        and "\n" not in source
        and "\\n" not in lines
        and "\r" not in lines
        and [bool(line.strip()) for line in lines.split("\n")]
        == [bool(line.strip()) for line in source.split("\\n")]
    ):
        translated = lines.replace("\n", "\\n")
    codes = _AMPERSAND_CODE_RE.findall(source)
    if (
        codes
        and "§" not in source
        and "&" not in translated
        and _SECTION_CODE_RE.findall(translated) == codes
    ):
        translated = _SECTION_CODE_RE.sub(r"&\1", translated)
    return translated


def with_fragment_edges(item: dict[str, Any], translated: object) -> object:
    """語言檔中帶前後空白的單字片段（見 ``_fragment_edges``）譯文改用原文的前後空白。

    舊版 ``.lang`` 補回的 `` and ``、`` to `` 是串接在介面文字中間的片段，前後空白是分隔字元；
    模型常把它們去掉，寫回時依原文補回。不是片段、或譯文不是字串時原樣回傳。
    """
    if not isinstance(translated, str) or not translated.strip():
        return translated
    edges = _fragment_edges(item, item.get("source_text") or item.get("text"))
    if edges is None:
        return translated
    return f"{edges[0]}{translated.strip()}{edges[1]}"


def _key_context(item: dict[str, Any]) -> str | None:
    """需要附上語言檔鍵的項目回傳鍵，其他回傳 None。"""
    key = item.get("path")
    if not key:
        return None
    source = item.get("source_text") or item.get("text")
    return str(key) if needs_key_context(kind_for_item(item), source) else None


def _source_of(item: dict[str, Any]) -> str:
    """項目的原文；優先取未遮蔽的 ``source_text``。"""
    return str(item.get("source_text") or item.get("text") or "")


def is_trusted_exact(item: dict[str, Any]) -> bool:
    """整句譯文直接取自已審核資料庫或官方語系，不是模型產生的。"""
    return bool(item.get("_reviewed_exact") or item.get("_official_exact"))


def lost_link_issues(item: dict[str, Any], translated: str) -> list[str]:
    """AI 譯文缺少的 ``[文字](目標)`` 連結目標；只檢查含冒號的頁面、物品與網址目標。

    只用在 AI 的新譯文。已審核或官方的整句譯文可能刻意調整連結，不在這裡判斷；
    ``_quality_gate`` 覆寫的修復流程沿用自己的規則。
    """
    source = _source_of(item)
    if (
        "](" not in source
        or callable(item.get("_quality_gate"))
        or is_trusted_exact(item)
    ):
        return []
    lost = Counter(markdown_link_targets(source))
    lost.subtract(Counter(markdown_link_targets(translated)))
    return [
        f"少了 {count} 個連結目標「{target}」"
        for target, count in lost.items()
        if count > 0
    ]


def _has_printf(item: dict[str, Any]) -> bool:
    """項目原文是否有執行期的 printf 參數、``%%`` 或 ``%n``。

    範圍與品質檢查相同：依 ``kind_for_item`` 的類型與項目的方言取 ``runtime_printf_text``
    （手冊的行內程式碼與連結目標是範例，不算），只有一般百分比文字或網址編碼時不算。
    原文取未遮蔽的 ``source_text``（遮蔽會改變 ``%`` 相鄰的文字），沒有時用 ``text``。
    """
    source = str(item.get("source_text") or item.get("text") or "")
    if "%" not in source:
        return False
    dialect = format_dialect_for_item(item)
    runtime = runtime_printf_text(source, kind_for_item(item), dialect=dialect)
    parsed = parse_printf(runtime, dialect)
    return bool(parsed.references or parsed.literals)


_DIALECTS: frozenset[str] = frozenset({"compatible", "java", "minecraft"})


def format_dialect_for_item(item: dict[str, Any]) -> FormatDialect:
    """項目指定的格式方言（``_format_dialect``）；沒有指定時是 compatible。

    只有確知字串直接交給 Java Formatter 或 Minecraft 原生 translatable 的呼叫端才設定；
    提示詞、AI 重試與最終寫入檢查都讀同一個值。未知的值直接拋錯，不默默改用 compatible。
    """
    dialect = item.get("_format_dialect") or "compatible"
    if dialect not in _DIALECTS:
        raise ValueError(f"未知的格式方言：{dialect!r}")
    return dialect  # type: ignore[return-value]


def kind_for_item(item: dict[str, Any]) -> str | None:
    """解析項目所帶的資料庫種類，包含獨立 Markdown 項目。"""
    kind = item.get("_kind")
    if not kind:
        ident = item.get("db_ident")
        kind = ident[0] if isinstance(ident, (tuple, list)) and ident else None
    if kind:
        return str(kind)
    cache_type = str(item.get("cache_type") or "")
    if cache_type == "md":
        return KIND_GUIDE
    if cache_type == "patchouli":
        return KIND_PATCHOULI
    if cache_type == KIND_LANG:
        return KIND_LANG
    return None


def format_spec_for_item(item: dict[str, Any]) -> dict[str, object] | None:
    """只為結構化翻譯種類建立請求負載格式規格。"""
    kind = kind_for_item(item)
    if not structured_kind(kind):
        return None
    source = str(item.get("source_text") or item.get("text") or "")
    return format_spec(source)


def build_payload_item(
    item: dict[str, Any],
    item_id: str,
    *,
    retry_reasons: Iterable[str] = (),
    format_issues: Iterable[str] = (),
    terminology_issues: Iterable[str] = (),
) -> dict[str, object]:
    """建立單筆品質重試 payload，保留格式、重試原因與術語問題資訊。"""
    payload: dict[str, object] = {
        "id": str(item_id),
        "value": str(item.get("text") or ""),
    }
    key = _key_context(item)
    if key is not None:
        payload["key"] = key
    spec = format_spec_for_item(item)
    if spec is not None:
        payload["format_spec"] = spec
    reasons = list(retry_reasons)
    issues = list(format_issues)
    if reasons:
        payload["retry_reasons"] = reasons
    if issues:
        payload["format_issues"] = issues
    term_issues = list(terminology_issues)
    if term_issues:
        payload["terminology_issues"] = term_issues
    return payload


def build_translation_payload(
    items: Iterable[dict[str, Any]],
    *,
    item_ids: Iterable[str] | None = None,
) -> dict[str, list[dict[str, object]]]:
    """使用與重試相同的項目建立器產生一般翻譯負載。"""
    values = list(items)
    ids = (
        list(item_ids) if item_ids is not None else [str(i) for i in range(len(values))]
    )
    if len(ids) != len(values):
        raise ValueError("payload item IDs and items must have the same length")
    return {
        "items": [
            build_payload_item(item, item_id)
            for item, item_id in zip(values, ids, strict=True)
        ]
    }


def estimate_key_context_tokens(item: dict[str, Any], estimate_text_tokens) -> float:
    """估算附上語言檔鍵（``key`` 欄位）額外加入的輸入 Token 數量。"""
    key = _key_context(item)
    if key is None:
        return 0.0
    return estimate_text_tokens(json.dumps({"key": key}, ensure_ascii=False))


def estimate_format_spec_tokens(item: dict[str, Any], estimate_text_tokens) -> float:
    """估算格式規格額外加入的輸入 Token 數量。"""
    spec = format_spec_for_item(item)
    if spec is None:
        return 0.0
    return estimate_text_tokens(json.dumps({"format_spec": spec}, ensure_ascii=False))


__all__ = [
    "FORMAT_POLICY_PROMPT",
    "KEY_CONTEXT_MAX_CHARS",
    "KEY_CONTEXT_SPACES",
    "KIND_KUBEJS_LANG",
    "KIND_LANG",
    "LANG_KEY_CONTEXT_PROMPT",
    "LANG_KINDS",
    "LANG_SEMANTIC_FORMAT_POLICY_PROMPT",
    "LINK_TAG_FORMAT_POLICY_PROMPT",
    "MARKDOWN_LINK_FORMAT_POLICY_PROMPT",
    "NAME_USAGES",
    "PATCHOULI_SEMANTIC_FORMAT_POLICY_PROMPT",
    "PRINTF_FORMAT_POLICY_PROMPT",
    "STRUCTURED_FORMAT_POLICY_PROMPT",
    "STRUCTURED_KINDS",
    "build_payload_item",
    "build_translation_payload",
    "estimate_format_spec_tokens",
    "estimate_key_context_tokens",
    "format_dialect_for_item",
    "format_policy_for_items",
    "format_spec_for_item",
    "kind_for_item",
    "lang_fragment_edges",
    "needs_key_context",
    "normalize_legacy_prompt",
    "restore_marker_style",
    "structured_kind",
    "usage_key",
    "with_fragment_edges",
]
