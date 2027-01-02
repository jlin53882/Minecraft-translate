"""譯文檢查的每個入口都要交代「數字與方向」查不查。

``translation_issues`` 只檢查格式；AI 譯文的數字、單位與方向由 ``meaning_conflicts`` 檢查。
新增檢查規則時最常漏掉的就是其他入口（重翻、修復、跨版本沿用、指南、智慧校對），所以由這裡
列出全部入口：同一個函式兩種都查，或登記只查格式的理由。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORMAT_CHECK = "translation_issues"
#: 會檢查數字與方向的函式；後三個另外排除已審核與非 AI 的譯文
MEANING_CHECKS = {
    "meaning_conflicts",
    "untrusted_conflicts",
    "_is_unconfirmed_conflict",
    "is_untrusted_conflict",
}
_DB = "translation_tool/translation_db/"
#: 只檢查格式的入口（路徑::函式 -> 理由）
FORMAT_ONLY = {
    "app/services_impl/cache/cache_services.py::cache_update_dst_service": "使用者手動編輯快取",
    "app/services_impl/moddb_translate_service.py::_quality_issues_for_item": "整理共用迴圈已判定的退回原因",
    "app/services_impl/moddb_translate_service.py::_translate_rows.on_translated_item": "共用迴圈沒有標記已檢查時的格式備援",
    f"{_DB}content_identity.py::same_original": "比較兩份原文，不是譯文",
    f"{_DB}cross_version_review.py::reference_issues": "跨版本審核列出參考譯文的格式問題，由使用者決定",
    f"{_DB}cross_version_review.py::target_issues": "跨版本審核列出目前譯文的格式問題，由使用者決定",
    f"{_DB}quality.py::format_mismatches": "語系檔格式檢查，不知道譯文來源",
    f"{_DB}quality.py::quality_state": "格式品質標記",
    f"{_DB}quality.py::matches_quality": "格式品質篩選",
    f"{_DB}repository.py::TranslationDB.adopt_current_translation_for_variant": "使用者指定其他原文採用目前譯文",
    f"{_DB}same_text_review.py::_check": "同文統一寫入使用者選定的譯文",
    f"{_DB}smart_review_apply.py::SmartReviewApplyMixin._save_smart_review_draft_json": "使用者的草稿，套用時才寫入資料庫",
    f"{_DB}smart_review_apply.py::SmartReviewApplyMixin.save_smart_review_draft": "使用者的草稿，套用時才寫入資料庫",
}


def _calls_by_function(source: str) -> dict[str, set[str]]:
    """``函式的完整名稱 -> 直接呼叫的函式名稱``。"""
    found: dict[str, set[str]] = {}

    def visit(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = name
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = f"{name}.{child.name}".lstrip(".")
            elif isinstance(child, ast.Call):
                target = child.func
                called = getattr(target, "attr", getattr(target, "id", ""))
                found.setdefault(name, set()).add(called)
            visit(child, inner)

    visit(ast.parse(source), "")
    return found


def _format_only_functions(source: str) -> set[str]:
    return {
        name
        for name, called in _calls_by_function(source).items()
        if FORMAT_CHECK in called and not called & MEANING_CHECKS
    }


def test_every_format_check_also_covers_meaning_or_explains_why_not() -> None:
    actual = {
        f"{path.relative_to(ROOT).as_posix()}::{name}"
        for folder in ("app", "translation_tool")
        for path in sorted((ROOT / folder).rglob("*.py"))
        for name in _format_only_functions(path.read_text(encoding="utf-8-sig"))
    }
    missing = sorted(actual - FORMAT_ONLY.keys())
    assert not missing, (
        "這些函式只檢查譯文格式，數字或方向翻反的 AI 譯文會通過："
        f"{missing}。會沿用或寫入 AI 譯文時，一併呼叫 meaning_conflicts（已審核與非 AI 的譯文要排除，"
        "資料庫譯文用 TranslationResolver.untrusted_conflicts）；確定不需要時，在 FORMAT_ONLY 寫明理由。"
    )
    stale = sorted(FORMAT_ONLY.keys() - actual)
    assert not stale, f"FORMAT_ONLY 有已經不存在或已經補上檢查的項目，請移除：{stale}"


def test_the_scan_finds_a_function_that_forgets_the_meaning_check() -> None:
    source = (
        "def good(a, b):\n    return translation_issues(a, b) + meaning_conflicts(a, b)\n"
        "class Db:\n    def copy(self, a, b):\n        return quality.translation_issues(a, b)\n"
    )
    assert _format_only_functions(source) == {"Db.copy"}
