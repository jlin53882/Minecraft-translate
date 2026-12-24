"""智慧校對的規則指紋：判斷歷史中的 AI 結果是不是用目前這組規則得到的。

指紋涵蓋會影響 AI 判斷的固定內容（主要、修復與補充 context 的提示詞、非預設語系的補充
段落、回應格式），不含條目內容、金鑰或使用者資料。模型與供應商另外比對。
"""

from __future__ import annotations

import hashlib
import json
from functools import cache

from translation_tool.translation_db.smart_review_escalation import (
    SMART_REVIEW_ESCALATION_PROMPT,
)
from translation_tool.translation_db.smart_review_prompt import (
    SMART_REVIEW_REPAIR_SYSTEM_PROMPT,
    SMART_REVIEW_SYSTEM_PROMPT,
    smart_review_response_schema,
    source_locale_supplement,
)


@cache
def smart_review_rules_fingerprint() -> str:
    """目前規則的 SHA-256；任何一段提示詞或回應格式改變都會得到不同的值。"""
    parts = (
        SMART_REVIEW_SYSTEM_PROMPT,
        SMART_REVIEW_REPAIR_SYSTEM_PROMPT,
        SMART_REVIEW_ESCALATION_PROMPT,
        source_locale_supplement("pt_br"),
        json.dumps(smart_review_response_schema(["0"]), sort_keys=True),
    )
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


__all__ = ["smart_review_rules_fingerprint"]
