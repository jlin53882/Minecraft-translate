"""建立翻譯批次的品質修復重試資料與流程。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from translation_tool.core.format_tokens import FormatDialect
from translation_tool.core.lm_format_policy import (
    build_payload_item,
    format_dialect_for_item,
    kind_for_item,
    lost_link_issues,
)
from translation_tool.core.meaning_conflicts import meaning_conflicts
from translation_tool.core.official_locale import (
    terminology_issues as glossary_terminology_issues,
)
from translation_tool.plugins.shared.rich_text_shield import (
    inspect_shielded_translation,
)
from translation_tool.translation_db.quality import (
    guide_structure_issues,
    token_issues_for_kind,
    translation_issues,
)

# 同一批次的品質重試最多進行幾輪；每輪只重送仍不合格的項目。
QUALITY_RETRY_MAX_ROUNDS = 2

QUALITY_RETRY_INSTRUCTION = (
    "這是翻譯品質修復重試，請同時處理每個項目列出的問題。\n"
    "如果 retry_reasons 表示翻譯結果與原文相同，請重新翻譯，不要直接複製原文。\n"
    "format_issues 是程式依原文與譯文比對產生的硬性問題，不可以忽略或重新解讀；"
    "請依目前 payload 的原文重新翻譯，不要沿用上一版錯誤格式。\n"
    "printf 參數問題（如「參數 2 的 %d」）指第 2 個參數應有的格式；調整語序時改用明確編號"
    "（%1$s、%2$d）並保留原文的旗標、寬度、精度與大小寫，不可只交換未編號的參數。\n"
    "合法的同一段落軟折行不需要恢復成英文原本的行數；只有 format_issues 指出的硬結構需要修正。\n"
    "「數字不同」「單位互換」「方向相反」指譯文的數量或方向與原文不符，請依原文改正。\n"
    "terminology_issues 是程式依已審核或官方術語表找出的漏譯，必須在同一項目譯文中使用指定的目標詞。\n"
    "修復時仍須保留原文的主體、動作、對象、條件、否定、數量、單位、時間、比較與因果；"
    "不可只修格式或術語就省略完整語意，也不可把限定條件改成一般敘述。\n"
    "請維持原本翻譯語意，不要輸出說明文字，只回傳相同項目 ID 的結構化 JSON 翻譯結果。"
)

# Keep this compatibility name for private/external imports; active batch flow uses
# the combined quality retry instruction below.
FORMAT_MISMATCH_RETRY_INSTRUCTION = QUALITY_RETRY_INSTRUCTION


@dataclass(frozen=True)
class QualityRetryBatch:
    """A candidate-only retry containing all quality failure categories."""

    positions: tuple[int, ...]
    item_ids: tuple[str, ...]
    items: tuple[dict, ...]
    payload: dict
    id_to_item: dict[str, dict]


def quality_issues(source_item: dict, translated_text: str) -> list[str]:
    """LM 結果的品質判斷：佔位符空間的數量標記，加上還原後的指南結構標記。

    ``source_item`` 是送出的批次項目。帶有 ``_shielded`` 的指南段落，數量標記在佔位符
    空間比對；指南結構標記則先還原行內保護，與寫入與審查用的規則相同。
    """
    kind = kind_for_item(source_item)
    dialect = format_dialect_for_item(source_item)
    shielded = source_item.get("_shielded")
    candidate = translated_text
    if shielded is not None and getattr(shielded, "shields", None):
        checked = inspect_shielded_translation(candidate, shielded)
        candidate = checked.normalized_text
        raw_translated = checked.restored_text
        shield_issues = list(checked.issues)
    else:
        raw_translated = candidate
        shield_issues = []
    raw_source = str(source_item.get("source_text") or "")
    if shielded is not None and raw_source and not shield_issues:
        # 保護標記都完整還原時，在原文空間比對：遮蔽會改變相鄰文字（``&a% d`` 遮蔽成
        # ``$C0$% d`` 後，``% d`` 從可能是一般文字變成確定的參數），與最終把關不一致
        issues = token_issues_for_kind(
            raw_source, raw_translated, kind=kind, dialect=dialect
        )
    else:
        issues = token_issues_for_kind(
            source_item.get("text"), candidate, kind=kind, dialect=dialect
        )
    # 最終寫入前的驗證（translation_issues）涵蓋色碼、自訂標記等更多類別；
    # 重試判定必須使用同一套規則，否則這些項目永遠不會被重試，卻在驗證時被擋下。
    final_gate = _final_gate_issues(
        source_item, raw_source, raw_translated, kind, dialect
    )
    combined = [
        *shield_issues,
        *issues,
        *guide_structure_issues(raw_source, raw_translated, kind=kind),
        *lost_link_issues(source_item, raw_translated),
    ]
    return [*combined, *(issue for issue in final_gate if issue not in combined)]


def _final_gate_issues(
    source_item: dict,
    raw_source: str,
    raw_translated: str,
    kind: str | None,
    dialect: FormatDialect = "compatible",
) -> list[str]:
    """與最終驗證相同的格式診斷與語意衝突；呼叫端可用 ``_quality_gate`` 覆寫（如修復模式）。"""
    gate = source_item.get("_quality_gate")
    if callable(gate):
        return list(gate(raw_source, raw_translated))
    if not raw_source:
        return []
    return [
        *translation_issues(raw_source, raw_translated, kind=kind, dialect=dialect),
        *meaning_conflicts(raw_source, raw_translated),
    ]


def build_quality_retry_batch(
    source_items: list[dict],
    translated_items: list[dict],
    item_ids: list[str],
    *,
    retry_same_as_source: bool,
    include_official: bool = True,
    include_moddb_reviewed: bool = True,
    terminology_cache: Mapping[int, Sequence[tuple[str, str]]] | None = None,
) -> QualityRetryBatch:
    """選出格式或術語品質不合格的項目，並建立下一次修復請求的批次資料。"""
    positions: list[int] = []
    candidate_ids: list[str] = []
    candidate_items: list[dict] = []
    payload_items: list[dict[str, object]] = []
    id_to_item: dict[str, dict] = {}

    for position, (source, translated, item_id) in enumerate(
        zip(source_items, translated_items, item_ids, strict=True)
    ):
        source_text = source.get("text")
        translated_text = translated.get("text")
        if not isinstance(source_text, str) or not isinstance(translated_text, str):
            continue

        retry_reasons: list[str] = []
        if (
            retry_same_as_source
            and not translated.get("_untranslated")
            and translated_text == source_text
            and any(char.isalpha() for char in source_text)
        ):
            retry_reasons.append("翻譯結果與原文相同")

        issues = quality_issues(source, translated_text)
        term_issues = glossary_terminology_issues(
            source,
            translated_text,
            include_official=include_official,
            include_moddb_reviewed=include_moddb_reviewed,
            terms=(
                terminology_cache.get(id(source))
                if terminology_cache is not None
                else None
            ),
        )
        if not retry_reasons and not issues and not term_issues:
            continue

        payload_item = build_payload_item(
            source,
            item_id,
            retry_reasons=retry_reasons,
            format_issues=issues,
            terminology_issues=term_issues,
        )

        positions.append(position)
        candidate_ids.append(item_id)
        candidate_items.append(source)
        payload_items.append(payload_item)
        id_to_item[item_id] = source

    return QualityRetryBatch(
        positions=tuple(positions),
        item_ids=tuple(candidate_ids),
        items=tuple(candidate_items),
        payload={"items": payload_items},
        id_to_item=id_to_item,
    )
