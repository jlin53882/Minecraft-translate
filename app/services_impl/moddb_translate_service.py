"""Mod 資料庫批次機翻服務：把資料庫裡「沒有任何譯文」的條目交給機翻引擎，結果寫回資料庫。

流程：先沿用其他版本已有的相同譯文（不呼叫 AI）→ 挑出仍未翻譯的條目（可限定模組與筆數）
→ 分批機翻 → 每批檢查特殊字元（換行、`§`、`%s` 等）是否與原文一致 → 一致者以「AI 機翻」
來源寫回。只填空白、不覆蓋任何既有譯文；來源優先序最低，之後的人工或匯入譯文會自動蓋過。結果預設也會寫入翻譯快取（可關閉）。
"""

from __future__ import annotations

import logging
import sqlite3
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any

from app.services_impl.logging_service import UI_LOG_HANDLER
from app.services_impl.moddb_service import (
    database_problem,
    open_database,
    warm_stats_quietly,
)
from app.services_impl.moddb_translate_drafts import DraftOrigin, MachineDraft
from app.services_impl.moddb_translate_merge import (
    MergedSelection,
    select_merged_rows,
)
from app.services_impl.moddb_translate_report import (
    QUALITY_STATUS,
    format_backend_summary,
    write_quality_report,
    write_replace_rule_conflicts,
)
from app.services_impl.moddb_translate_variants import (
    count_scope_untranslated,
    is_variant_row,
    variant_candidate_rows,
)
from app.services_impl.pipelines._pipeline_logging import (
    ensure_pipeline_logging,
    mirror_session_log,
)
from app.tasks.task_session import add_log_unmirrored
from translation_tool.core.batch_events import format_batch_event_for_log
from translation_tool.core.lm_batch_planner import (
    count_planned_batches,
    group_items_by_batch_key,
)
from translation_tool.core.lm_config_rules import get_translation_provider
from translation_tool.core.lm_format_policy import format_dialect_for_item
from translation_tool.core.lm_moddb_context import attach_moddb_context
from translation_tool.core.lm_translator_main import (
    estimate_batch_fixed_input_tokens,
    translate_batch_smart,
)
from translation_tool.core.lm_translator_shared import invoke_translation_batch
from translation_tool.core.lm_translator_shared_loop import _get_default_batch_size
from translation_tool.core.lm_translator_skeleton import (
    TranslatorHooks,
    run_translator_skeleton,
)
from translation_tool.core.source_locale import is_default_source_locale
from translation_tool.translation_db.models import WriteBackItem
from translation_tool.translation_db.quality import translation_issues
from translation_tool.translation_db.run_progress import (
    RunProgress,
    estimate_batches,
    format_duration,
    format_live,
    tick_live,
)
from translation_tool.translation_db.schema import cache_type_for_kind
from translation_tool.utils.cache_manager import (
    add_to_cache_with_receipt,
    save_translation_cache,
)
from translation_tool.utils.cancellation import (
    TaskCancelled,
    cancel_scope,
    is_cancelled,
)
from translation_tool.utils.config_manager import load_config, resolve_project_path
from translation_tool.utils.replace_rules import find_replacement_conflicts
from translation_tool.utils.text_processor import load_replace_rules

# View 經由本模組取用進度格式化函式（View 不直接 import translation_tool 引擎）
__all__ = [
    "ABORT_AFTER_FAILURES",
    "DEFAULT_LIMIT",
    "TranslateOptions",
    "TranslateReport",
    "estimate_batch_count",
    "estimate_scope_batches",
    "estimate_scope_plan",
    "format_duration",
    "format_live",
    "plan_batches",
    "run_moddb_translate_service",
    "tick_live",
]

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 2000
_FLAGGED_LOG_LIMIT = 20
DB_FLUSH_RETRIES = 3  # 寫入資料庫失敗時的重試次數
# 回填原因屬於單一項目本身（不是 API 連線或設定問題）時，不計入連續失敗
_ITEM_SPECIFIC_FALLBACKS = frozenset({"oversized_item"})
ABORT_AFTER_FAILURES = 500  # 連續這麼多筆都沒翻成功就中止（API Key／模型設定有問題）


@dataclass(frozen=True)
class TranslateOptions:
    """批次機翻的選項。"""

    version: str
    mod_ids: tuple[str, ...] = ()  # 空 = 全部模組
    # 單次最多送 AI 幾筆（相同原文合併後的筆數，同組條目不另計）；0 = 不限
    limit: int = DEFAULT_LIMIT
    # 只翻這個條目類型；None = 全部類型。只影響一般機翻（格式修復在預覽中另有類型篩選）
    kind: str | None = None
    dry_run: bool = False
    reuse_other_versions: bool = True
    write_cache: bool = True  # 結果除了寫入資料庫，也寫入翻譯快取（「快取資料」資料夾）
    # 快取寫入方式：False = 寫入編號分片（滿 2,500 筆自動換下一片）；True = 每次另存成獨立的時間戳分片
    new_cache_shard: bool = False
    # 格式修復：連「只有實際換行數不同」的項目也送 AI，且輸出必須與原文換行數一致
    repair_newline_only: bool = False
    # 格式修復：原文與舊譯文都相同的其他版本條目一併改成新譯文
    repair_sync_other_versions: bool = False
    # 格式修復：連已審核（含舊資料人工譯文）的項目也送 AI；預設略過，避免改寫已審核譯文
    repair_include_reviewed: bool = False
    # 也翻譯沒有譯文的其他原文（鍵值相同、原文與主原文不同）；預設不含
    include_variants: bool = False


@dataclass
class TranslateReport:
    """批次機翻的結果統計。"""

    candidates: int = 0  # 這次要處理的未翻譯條目數（含相同原文合併的同組條目）
    ai_items: int = 0  # 相同原文合併後實際送 AI 的筆數
    merged: int = 0  # 因相同原文合併、不必另外送 AI 的條目數
    reused: int = 0  # 沿用其他版本譯文（未呼叫 AI）
    translated: int = 0  # AI 已回傳
    written: int = 0  # 已寫入資料庫（含其他原文）
    variant_candidates: int = (
        0  # 候選中沒有譯文的其他原文筆數（含同組；勾選「包含其他原文」才有）
    )
    variant_written: int = 0  # 其中已寫入其他原文的筆數
    flagged: int = 0  # 特殊字元與原文不一致，未寫入（含同組條目）
    flagged_twins: int = 0  # 品質退回的代表條目底下、一併未寫入的同組條目數
    status: str = "DONE"
    dry_run: bool = False
    remaining: int = 0  # 這次的候選中仍未寫入的筆數（含特殊字元不一致）
    # 整個範圍（版本＋所選模組）仍未翻譯的筆數；預覽與執行結束時各算一次，讀取失敗為 None
    scope_remaining: int | None = None
    flagged_samples: list[str] = field(default_factory=list)
    # 特殊字元不一致而沒寫入的條目：條目 id → AI 回傳的譯文與當時的條目身分（畫面「檢視」用，預填給人工修正）
    flagged_entries: dict[int, MachineDraft] = field(default_factory=dict)
    batches: int = 0  # 實際完成的批數
    planned_batches: int = 0  # 開始時依相同 planner 估出的批數下界
    elapsed_sec: float = 0.0
    # Structured counters shared by the batch loop, backend log, and UI summary.
    ai_response: int = 0
    quality_retry_candidates: int = 0
    quality_retry_fixed: int = 0
    quality_retry_unresolved: int = 0
    quality_retry_quota_failed: int = 0
    contract_failed_items: int = 0
    max_tokens_items: int = 0
    quality_rejected: int = 0
    source_fallback: int = 0
    cache_written: int = 0
    db_written: int = 0
    untranslated: int = 0
    oversized_items: int = 0
    quality_issue_records: list[dict[str, Any]] = field(default_factory=list)
    quality_issues_file: str | None = None
    replace_rule_conflicts_file: str | None = None
    batch_no: int = 0  # 已完成的批次數（品質問題清單用來標示所屬批次）
    replace_rule_conflicts: int = 0
    replace_rule_conflict_details: list[dict[str, Any]] = field(default_factory=list)
    replace_rule_scan_ok: bool = True
    contract_errors: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """轉成供 UI、log 或測試使用的字典；寫進 JSON 前先經過 ``plain_summary``。"""
        return {
            "candidates": self.candidates,
            "ai_items": self.ai_items,
            "merged": self.merged,
            "reused": self.reused,
            "translated": self.translated,
            "written": self.written,
            "variant_candidates": self.variant_candidates,
            "variant_written": self.variant_written,
            "flagged": self.flagged,
            "flagged_entries": dict(self.flagged_entries),
            "status": self.status,
            "dry_run": self.dry_run,
            "remaining": self.remaining,
            "scope_remaining": self.scope_remaining,
            "batches": self.batches,
            "planned_batches": self.planned_batches,
            "elapsed_sec": self.elapsed_sec,
            "metrics": dict(self.metrics),
            "ai_response": self.ai_response,
            "quality_retry_candidates": self.quality_retry_candidates,
            "quality_retry_fixed": self.quality_retry_fixed,
            "quality_retry_unresolved": self.quality_retry_unresolved,
            "quality_retry_quota_failed": self.quality_retry_quota_failed,
            "contract_failed_items": self.contract_failed_items,
            "max_tokens_items": self.max_tokens_items,
            "quality_rejected": self.quality_rejected,
            "source_fallback": self.source_fallback,
            "cache_written": self.cache_written,
            "db_written": self.db_written,
            "untranslated": self.untranslated,
            "oversized_items": self.oversized_items,
            "quality_issues_file": self.quality_issues_file,
            "replace_rule_conflicts": self.replace_rule_conflicts,
        }


def _update_remaining(report: TranslateReport) -> None:
    """Keep the KPI scoped to this run and retain items that were not written.

    Flagged results are processed but deliberately not written back, so
    ``candidates - written`` includes both unprocessed and flagged items.
    """
    report.remaining = max(0, report.candidates - report.written)


def _grouped_items(db, rows, *, check=None, locales=None) -> list[dict[str, Any]]:
    """候選列轉成依批次邊界穩定分組的項目，並附上可信的來源語系（一次查詢，不逐筆）。

    ``locales`` 是呼叫端已查好的來源語系；沒有提供時才查詢資料庫。
    """
    if locales is None:
        locales = db.source_locales_for_entries([int(row[0]) for row in rows])
    return group_items_by_batch_key(
        build_items(rows, check=check, source_locales=locales), check=check
    )


def build_items(
    rows: list[tuple[int, str, str, str, str]],
    *,
    check: Callable[[], None] | None = None,
    source_locales: Mapping[int, str | None] | None = None,
) -> list[dict[str, Any]]:
    """資料庫條目轉成引擎項目；``check`` 可在每列轉換前執行 deadline/cancel 檢查。

    ``source_locales`` 是每個條目可信的來源語系（見 ``TranslationDB.source_locales_for_entries``）。
    來源身份與 Prompt 補充分離：只要資料庫能確認 locale，就把它保存到
    ``source_locale``；只有非預設語系會加入額外批次分組，Prompt 是否補充
    由共用來源語系策略另外決定。無法確認時也保留 ``None``，讓快取層能
    明確拒絕把 unknown 當成已知語系重用。
    """
    items = []
    for eid, kind, mod_id, key, en_us in rows:
        if check is not None:
            check()
        locale = (source_locales or {}).get(eid)
        item = {
            "file": f"{mod_id}/{kind}",
            "path": key,
            "text": en_us,
            "source_text": en_us,
            # Guide (.md/.txt) keeps the Patchouli prompt flow but belongs
            # to the md cache bucket; .txt is intentionally included.
            "cache_type": cache_type_for_kind(kind),
            # The shared loop uses this boundary to prevent cross-module or
            # cross-kind payloads. Session state is attached later because
            # build_items is also used by preview/tests without a TaskSession.
            "_batch_group": (str(mod_id), str(kind)),
            "_entry_id": eid,
            "_kind": kind,
            "_mod_id": mod_id,
        }
        if source_locales is not None:
            item["source_locale"] = locale
        if not is_default_source_locale(locale):
            item["_batch_group"] = (str(mod_id), str(kind), str(locale))
        items.append(item)
    return items


def plan_batches(
    items: list[dict[str, Any]],
    *,
    check: Callable[[], None] | None = None,
    lm_cfg: dict[str, Any] | None = None,
    fixed_input_tokens_for_batch: Callable[[list[dict[str, Any]]], float] | None = None,
) -> int:
    """依實際 cache/profile、模組種類邊界與固定 prompt token 規劃批次。"""
    if lm_cfg is None:
        from translation_tool.utils.config_manager import load_config

        config = load_config()
        lm_cfg = config.get("lm_translator", {}) if isinstance(config, dict) else {}
    fixed = fixed_input_tokens_for_batch
    if fixed is None and lm_cfg.get("token_budget_enabled", True):
        fixed = partial(estimate_batch_fixed_input_tokens, lm_cfg=lm_cfg)
    return count_planned_batches(
        items,
        lm_cfg=lm_cfg,
        batch_size_for_type=lambda cache_type: _get_default_batch_size(
            cache_type, None
        ),
        fixed_input_tokens_for_batch=fixed,
        check=check,
    )


def _attach_translation_sessions(
    items: list[dict[str, Any]], *, operation_id: str, db, version: str | None = None
) -> None:
    """Attach one session/glossary to every kind belonging to the same module."""
    attach_moddb_context(
        items,
        operation_id=operation_id,
        mc_version=version,
        reviewed_glossary_loader=db.reviewed_lang_glossary,
        reviewed_exact_loader=getattr(db, "reviewed_exact_glossary", None),
    )


def estimate_batch_count(total: int, cache_type: str = "lang") -> int:
    """筆數 → 預估批數（畫面在開始前顯示；依設定的每批筆數）。"""
    if total <= 0:
        return 0
    return estimate_batches(
        {cache_type: total}, lambda k: _get_default_batch_size(k, None)
    )


def estimate_scope_plan(
    db,
    *,
    version: str,
    mod_ids: tuple[str, ...] | list[str] = (),
    limit: int = 0,
    reuse_other_versions: bool = True,
    kind: str | None = None,
    include_variants: bool = False,
) -> tuple[int, int]:
    """回傳相同原文合併後實際送 AI 的筆數，以及共用 planner 規劃的批數。"""
    selection, locales = _load_merged_selection(
        db,
        version,
        mod_ids,
        limit,
        exclude_reusable=reuse_other_versions,
        kind=kind,
        include_variants=include_variants,
    )
    items = _grouped_items(db, list(selection.rows), locales=locales)
    _attach_translation_sessions(
        items,
        operation_id=f"count:{version}:{','.join(mod_ids)}",
        db=db,
        version=version,
    )
    return selection.ai_count, plan_batches(items)


def _load_merged_selection(
    db,
    version: str,
    mod_ids,
    limit: int,
    *,
    exclude_reusable: bool,
    kind: str | None,
    include_variants: bool = False,
) -> tuple[MergedSelection, dict[int, str | None]]:
    """讀出要送 AI 的未翻譯條目並合併相同原文，回傳（合併結果, 來源語系）。

    沒有上限、或前綴會讀到整個範圍的四分之一以上時讀整個範圍。否則先依查詢順序讀一段前綴（組數
    不足上限就加倍），再只重讀這些組所屬模組（同一個命名空間的所有模組包版本）的全部待翻列。同組條目
    一定在同一個內容模組裡，而前綴的每一列都在重讀範圍內且排在最前面，所以前 ``limit`` 組與
    同組條目都和「讀出整個範圍再分組」相同。

    ``include_variants``：沒有譯文的其他原文排在條目後面，只在條目已讀完（整個範圍，或前綴比
    要求的短）時接上；其他原文沒有可沿用的跨版本譯文，不受 ``exclude_reusable`` 影響。
    """

    def load(mods, fetch):
        rows = db.untranslated_entries(
            version, list(mods), fetch, exclude_reusable=exclude_reusable, kind=kind
        )
        locales = db.source_locales_for_entries([int(row[0]) for row in rows])
        main_count = len(rows)
        if include_variants and (fetch is None or main_count < fetch):
            extra, extra_locales = variant_candidate_rows(db, version, mods, kind)
            rows, locales = [*rows, *extra], {**locales, **extra_locales}
        return rows, locales, main_count

    # 前綴要讀到整個範圍的不小部分時，直接讀整個範圍比反覆加倍再重讀便宜
    total = (
        count_scope_untranslated(
            db, version, mod_ids, kind, include_variants=include_variants
        )
        if limit
        else 0
    )
    fetch = limit * 2
    while limit and fetch * 4 <= total:  # 沒有上限（0）時不讀前綴，直接讀整個範圍
        rows, locales, main_count = load(mod_ids, fetch)
        window = select_merged_rows(rows, locales, limit)
        if main_count < fetch:  # 排除可沿用條目後已讀完整個範圍
            return window, locales
        if window.ai_count >= limit:
            break
        fetch *= 2
    else:
        rows, locales, _main = load(mod_ids, None)
        return select_merged_rows(rows, locales, limit), locales
    namespaces = {row[2].split("@", 1)[0] for row in window.rows}
    related = [
        mod
        for mod in (mod_ids or db.mods(version))
        if mod.split("@", 1)[0] in namespaces
    ]
    rows, locales, _main = load(related, None)
    return select_merged_rows(rows, locales, limit), locales


def estimate_scope_batches(
    db,
    *,
    version: str,
    mod_ids: tuple[str, ...] | list[str] = (),
    limit: int = 0,
    reuse_other_versions: bool = True,
    kind: str | None = None,
    include_variants: bool = False,
) -> int:
    """Return the planned batch count for the exact filtered AI rows."""
    return estimate_scope_plan(
        db,
        version=version,
        mod_ids=mod_ids,
        limit=limit,
        reuse_other_versions=reuse_other_versions,
        kind=kind,
        include_variants=include_variants,
    )[1]


def _log(session, text: str, level: str = "info") -> None:
    mirror_session_log(session, logger, text, level, prefix="[Mod 資料庫機翻] ")


def _log_backend(text: str, level: str = "info") -> None:
    """Write detail to the backend without feeding it back into the UI."""
    logger.log(
        getattr(logging, level.upper(), logging.INFO),
        text,
        extra={"ui_mirrored": True},
    )


def _log_split(session, ui_text: str, backend_text: str, level: str = "info") -> None:
    """Emit one concise UI line and one detailed backend record.

    畫面行以 ``add_log_unmirrored`` 寫入，不會被鏡像到後台，所以兩邊文字可以不同
    （符合 ``tests/test_log_pair_contract.py`` 的「不鏡像」例外）。"""
    add_log_unmirrored(session, ui_text, level)
    _log_backend(backend_text, level)


def _sync_loop_result(report: TranslateReport, result) -> None:
    """Copy shared-loop accounting into the single Mod DB report object."""
    report.ai_response = int(getattr(result, "ai_response", report.translated) or 0)
    report.translated = report.ai_response
    # cache_written 由 counted_cache_add 依 CacheAddReceipt.changed 累計；共享迴圈
    # 只知道「已接受」，不可用它的數字覆蓋。
    report.source_fallback = int(
        getattr(result, "source_fallback", report.source_fallback) or 0
    )
    report.quality_rejected = int(
        getattr(result, "quality_rejected", report.quality_rejected) or 0
    )
    report.untranslated = int(getattr(result, "untranslated", report.untranslated) or 0)
    report.max_tokens_items = int(
        getattr(result, "max_tokens_items", report.max_tokens_items) or 0
    )
    report.contract_failed_items = int(
        getattr(result, "contract_failed_items", report.contract_failed_items) or 0
    )
    report.oversized_items = int(
        getattr(result, "oversized_items", report.oversized_items) or 0
    )
    report.quality_retry_candidates = int(
        getattr(result, "quality_retry_candidates", report.quality_retry_candidates)
        or 0
    )
    report.quality_retry_fixed = int(
        getattr(result, "quality_retry_fixed", report.quality_retry_fixed) or 0
    )
    report.quality_retry_unresolved = int(
        getattr(result, "quality_retry_unresolved", report.quality_retry_unresolved)
        or 0
    )
    report.quality_retry_quota_failed = int(
        getattr(
            result,
            "quality_retry_quota_failed",
            report.quality_retry_quota_failed,
        )
        or 0
    )
    report.contract_errors = list(
        getattr(result, "contract_errors", report.contract_errors) or ()
    )


def _report_day_dir() -> Path:
    """報告檔資料夾：與 app.log 同一個 ``logging.log_dir``／本地日期（YYYYMMDD）資料夾。"""
    config = load_config()
    logging_cfg = config.get("logging") if isinstance(config, dict) else None
    log_dir = (logging_cfg or {}).get("log_dir") or "logs"
    return resolve_project_path(str(log_dir)) / datetime.now().astimezone().strftime(
        "%Y%m%d"
    )


def _write_quality_issue_file(session, report: TranslateReport) -> None:
    """寫出品質問題清單（JSON＋CSV）與替換規則衝突明細；畫面只保留數量。"""
    try:
        day_dir = _report_day_dir()
    except (OSError, TypeError, ValueError, AttributeError) as exc:
        _log_backend(f"後台報告資料夾無法決定：{type(exc).__name__}: {exc}", "warning")
        return
    if report.replace_rule_scan_ok:  # 掃描失敗時保留當天原有的衝突報告
        try:
            path = write_replace_rule_conflicts(
                day_dir, report.replace_rule_conflict_details
            )
            report.replace_rule_conflicts_file = str(path) if path else None
        except (OSError, TypeError, ValueError) as exc:
            _log_backend(
                f"替換規則衝突報告寫入失敗：{type(exc).__name__}: {exc}", "warning"
            )
    if not report.quality_issue_records:
        return
    raw_task_id = str(
        getattr(session, "task_id", None)
        or getattr(session, "id", None)
        or "unknown-task"
    )
    try:
        report.quality_issues_file = str(
            write_quality_report(day_dir, raw_task_id, report.quality_issue_records)
        )
    except (OSError, TypeError, ValueError) as exc:
        _log_backend(f"品質問題報告寫入失敗：{type(exc).__name__}: {exc}", "warning")


def _collect_replace_rule_conflicts() -> list[dict[str, Any]] | None:
    """Read-only conflict detection on the rules the translator actually applies.

    掃描失敗回傳 ``None``（與「掃描成功、沒有衝突」的 ``[]`` 不同）。"""
    try:
        config = load_config()
        translator = config.get("translator", {}) if isinstance(config, dict) else {}
        configured_path = (
            translator.get("replace_rules_path", "replace_rules.json")
            if isinstance(translator, dict)
            else "replace_rules.json"
        )
        rules = load_replace_rules(str(configured_path))
        conflicts = find_replacement_conflicts(rules)
    except (OSError, TypeError, ValueError, AttributeError) as exc:
        # 衝突偵測只是診斷；失敗不可讓已寫入資料庫的翻譯任務變成錯誤。
        _log_backend(f"替換規則衝突偵測失敗：{type(exc).__name__}: {exc}", "warning")
        return None
    return [
        {
            "source_index": source_index,
            "source": source,
            "destination_index": destination_index,
            "destination": destination,
        }
        for source_index, source, destination_index, destination in conflicts
    ]


def _record_backend_summary(report: TranslateReport) -> None:
    """後台結束摘要：多行中文，完整明細在報告檔，不再塞單行 JSON。"""
    _log_backend(
        format_backend_summary(report),
        "warning" if report.status != "DONE" else "info",
    )


def _noop_cache(*_args, **_kwargs) -> bool:
    """不寫翻譯快取時使用（結果只存進資料庫）。"""
    return True


def _merge_summary_text(report: TranslateReport) -> str:
    """相同原文合併與「包含其他原文」的說明（都沒有時為空字串）；預覽與實際機翻共用同一段文字。"""
    parts = []
    if report.merged:
        parts.append(
            f"相同原文合併：{report.candidates:,} 筆條目只送 AI {report.ai_items:,} 筆"
            f"（{report.merged:,} 筆同原文條目沿用同一個譯文）"
        )
    if report.variant_candidates:
        parts.append(
            f"其中其他原文 {report.variant_candidates:,} 份（譯文只供流水線使用）"
        )
    return "；".join(parts)


def _select_rows(
    session, db, options: TranslateOptions, report: TranslateReport
) -> tuple[MergedSelection, dict[int, str | None], str] | None:
    """沿用其他版本譯文後挑出要機翻的條目並合併相同原文。

    回傳（合併結果, 來源語系, 讀取前的資料庫身分）；預覽或沒有條目時回傳 None（已寫好摘要）。
    上限套在合併後的組數上（見 ``_load_merged_selection``）。
    """
    database = db._database_identity()
    mods, kind = list(options.mod_ids), options.kind
    if options.reuse_other_versions and not options.dry_run:
        report.reused = db.reuse_from_other_versions(options.version, mods, kind=kind)
        if report.reused:
            _log(session, f"♻️ 沿用其他版本相同譯文 {report.reused} 筆（未呼叫 AI）")
    # 預覽不寫入，所以沿用的筆數用查詢估算，並從「要送 AI 的條目」中排除
    preview_reuse = options.dry_run and options.reuse_other_versions
    selection, locales = _load_merged_selection(
        db,
        options.version,
        mods,
        options.limit,
        exclude_reusable=preview_reuse,
        kind=kind,
        include_variants=options.include_variants,
    )
    rows = list(selection.rows)
    report.candidates = selection.entry_count
    report.ai_items = selection.ai_count
    report.merged = selection.merged_count
    report.variant_candidates = sum(
        1
        for row in (*rows, *(r for group in selection.twins.values() for r in group))
        if is_variant_row(row[0])
    )
    report.remaining = (
        count_scope_untranslated(
            db,
            options.version,
            mods,
            kind,
            include_variants=options.include_variants,
        )
        if options.dry_run
        else report.candidates
    )
    if options.dry_run:
        _report_preview_plan(session, db, options, report, rows, locales)
    elif not rows:
        _log(session, "沒有需要機翻的條目")
    elif report.merged:
        _log(session, f"🔗 {_merge_summary_text(report)}")
    if options.dry_run or not rows:
        session.set_progress(1.0)
        session.set_summary(report.as_dict())
        return None
    return selection, locales, database


def _report_preview_plan(
    session,
    db,
    options: TranslateOptions,
    report: TranslateReport,
    rows: list,
    locales: Mapping[int, str | None],
) -> None:
    """預覽：估算可沿用筆數、用實際 planner 規劃批數，並寫出預覽日誌（不呼叫 AI、不寫入）。"""
    mods, kind = list(options.mod_ids), options.kind
    report.scope_remaining = report.remaining
    if options.reuse_other_versions:
        report.reused = db.count_reusable(options.version, mods, kind=kind)
        _log(
            session,
            f"♻️ 預覽：其中約 {report.reused:,} 筆其他版本已有相同譯文，"
            "開始機翻時會直接沿用（不呼叫 AI）；"
            "只有「模組、鍵值、原文都相同」才算，原文不同的不會沿用",
        )
    preview_items = _grouped_items(db, rows, check=None, locales=locales)
    _attach_translation_sessions(
        preview_items,
        operation_id=f"preview:{getattr(session, 'id', '') or id(session)}",
        db=db,
        version=options.version,
    )
    report.planned_batches = plan_batches(preview_items)
    merge_note = _merge_summary_text(report)
    _log(
        session,
        f"🔎 預覽：{report.remaining:,} 筆未翻譯，本次將送 AI 翻譯 {report.ai_items:,} 筆"
        f"，預估約 {report.planned_batches:,} 批（未呼叫 AI、未寫入；"
        "實際時間依 API 速度而定，開始後每批結束會更新預估）"
        + (f"；{merge_note}" if merge_note else ""),
    )
    for _eid, _kind, mod_id, key, en_us in rows[:5]:
        _log(session, f"　{mod_id} / {key}：{en_us[:60]!r}")


def _flush_buffer(session, db, version, buffer, report, failures) -> None:
    """把緩衝寫進資料庫；寫入成功才清緩衝，失敗會重試，仍失敗就留著並記下錯誤。"""
    if not buffer:
        return
    for attempt in range(1, DB_FLUSH_RETRIES + 1):
        try:
            done = db.write_back(version, list(buffer), fill_other_versions=True)
        except Exception as exc:  # noqa: BLE001 - 持久化失敗需重試並回報
            failures["db_error"] = f"{type(exc).__name__}: {exc}"
            logger.error(
                "寫入資料庫失敗（第 %d/%d 次，待寫 %d 筆）: %s",
                attempt,
                DB_FLUSH_RETRIES,
                len(buffer),
                exc,
                extra={"ui_mirrored": True},
            )
            _log(
                session,
                f"寫入資料庫失敗（第 {attempt}/{DB_FLUSH_RETRIES} 次）：{exc}",
                "error",
            )
            continue
        buffer.clear()
        failures["db_error"] = ""
        report.written += done.written + done.variant_written
        report.variant_written += done.variant_written
        return


def _log_db_failure(session, buffer, failures) -> None:
    _log(
        session,
        f"❌ 資料庫寫入失敗，已停止後續翻譯；尚有 {len(buffer)} 筆譯文未寫入"
        f"（{failures['db_error'] or '最後補寫成功，但後續批次未執行'}）。"
        "請排除問題（磁碟空間/檔案鎖定）後重新執行。",
        "error",
    )


def _quality_issues_for_item(
    item: dict[str, Any], source: str, text: str
) -> list[str] | tuple[str, ...]:
    """Normalize the shared quality rejection before Mod DB write-back."""
    issues = item.get("_quality_issues") or translation_issues(
        source, text, kind=item.get("_kind"), dialect=format_dialect_for_item(item)
    )
    if item.get("_cache_rejected") and not issues:
        return ("格式驗證失敗",)
    return issues


def _record_quality_rejection(
    report: TranslateReport,
    item: dict[str, Any],
    selection: MergedSelection,
    origin: DraftOrigin,
) -> None:
    """把共享迴圈判定品質不符的項目計入報告（計數、樣本與完整清單）。

    同組條目（相同原文合併、沒有另外送 AI）一樣沒寫入，也列進待人工確認，預填同一個譯文；
    每筆草稿記自己的條目身分與原文，不沿用代表條目的。
    """
    report.translated += 1
    report.ai_response = report.translated
    entry_id = item.get("_entry_id")
    twins = selection.twins_of(entry_id)
    report.quality_rejected += 1
    report.flagged_twins += len(twins)
    report.flagged = report.quality_rejected + report.flagged_twins
    source = str(item.get("source_text") or "")
    translated = str(item.get("_quality_translation_text", item.get("text") or ""))
    issues = list(item.get("_quality_issues") or ())
    if not issues:
        issues = list(_quality_issues_for_item(item, source, translated))
    if isinstance(entry_id, int) and not is_variant_row(entry_id):
        row = (entry_id, item["_kind"], item["_mod_id"], item["path"], source)
        report.flagged_entries[entry_id] = origin.draft(row, translated)
    for twin in twins:
        if not is_variant_row(twin[0]):  # 其他原文不是條目，不能在條目校對開啟
            report.flagged_entries[int(twin[0])] = origin.draft(twin, translated)
    if len(report.flagged_samples) < _FLAGGED_LOG_LIMIT:
        report.flagged_samples.append(
            f"{item.get('_mod_id', '')} / {item.get('path', '')}：{'、'.join(issues)}"
        )
    report.quality_issue_records.append(
        {
            "kind": item.get("_kind", ""),
            "mod_id": item.get("_mod_id", ""),
            "key": item.get("path", ""),
            "issues": issues,
            "source_text": source,
            "translated_text": translated,
            "status": QUALITY_STATUS,
            "batch": report.batch_no + 1,
        }
    )


# 逐批差額要用到的報告計數（畫面行與後台行共用）
_BATCH_COUNT_KEYS = (
    "ai_response",
    "written",
    "source_fallback",
    "quality_rejected",
    "cache_written",
    "quality_retry_candidates",
    "quality_retry_fixed",
    "quality_retry_unresolved",
    "quality_retry_quota_failed",
)


def _count_quality_retry(report: TranslateReport, item: dict[str, Any]) -> None:
    """依共享迴圈標在項目上的旗標，即時累計品質重試結果（批次結束時就能顯示）。"""
    for flag, field_name in (
        ("_quality_retry_candidate", "quality_retry_candidates"),
        ("_quality_retry_fixed", "quality_retry_fixed"),
        ("_quality_retry_unresolved", "quality_retry_unresolved"),
        ("_quality_retry_quota_failed", "quality_retry_quota_failed"),
    ):
        if item.get(flag):
            setattr(report, field_name, getattr(report, field_name) + 1)


def _batch_ui_line(
    message: str,
    report: TranslateReport,
    current: dict[str, int],
    previous: dict[str, int],
) -> str:
    """由同一份報告計數組出單行批次摘要；正常批次不帶診斷欄位。"""
    batch_ai = current["ai_response"] - previous["ai_response"]
    batch_written = current["written"] - previous["written"]
    batch_fallback = current["source_fallback"] - previous["source_fallback"]
    batch_quality = current["quality_rejected"] - previous["quality_rejected"]
    batch_total = batch_ai + batch_fallback
    cache_type = message.partition("(")[2].partition(")")[0]
    progress = f"{report.ai_response + report.source_fallback}/{report.ai_items or report.candidates}"
    unwritten = []
    if batch_fallback:
        unwritten.append(f"{batch_fallback} 筆回填原文")
    if batch_quality:
        unwritten.append(f"{batch_quality} 筆品質不符")
    if unwritten:
        return (
            f"⚠️ 批次完成 ({cache_type}) | 寫入: {batch_written}/{batch_total} | "
            f"{'、'.join(unwritten)}，未寫入 | 總進度: {progress}"
        )
    return f"✅ 批次完成 ({cache_type}) | 成功: {batch_written} | 總進度: {progress}"


def _log_final_summary(session, report: TranslateReport) -> None:
    """依 ``_settle_report`` 已定案的狀態，寫出畫面與後台兩種摘要。"""
    final_level = "warning" if report.status != "DONE" else "info"
    quality_hint = (
        f" | 品質未通過 {report.quality_rejected} 筆，完整清單：{report.quality_issues_file}（同名 .csv 為表格版）"
        if report.quality_rejected and report.quality_issues_file
        else ""
    )
    merge_note = _merge_summary_text(report)
    _log_split(
        session,
        (
            f"{'⚠️' if final_level == 'warning' else '✅'} 翻譯完成 | "
            f"寫入 {report.written}/{report.candidates} | "
            f"仍有 {report.remaining} 筆需要處理 | 共送出 {report.batches:,} 批"
            f"{f' | {merge_note}' if merge_note else ''}{quality_hint}"
        ),
        f"完成（狀態 {report.status}）：送 AI {report.ai_items} 筆"
        f"（相同原文合併 {report.merged} 筆條目）、AI 回傳 {report.ai_response} 筆、"
        f"寫入 {report.written} 筆、品質拒絕 {report.quality_rejected} 筆、"
        f"來源回填 {report.source_fallback} 筆、MAX_TOKENS {report.max_tokens_items} 筆、"
        f"契約失敗 {report.contract_failed_items} 筆、快取寫入 {report.cache_written} 筆、"
        f"replace_rules 衝突 {report.replace_rule_conflicts} 筆；"
        f"此範圍仍有 {report.remaining} 筆未翻譯；"
        f"共送出 {report.batches:,} 批，耗時 {format_duration(report.elapsed_sec)}",
        final_level,
    )


def _settle_report(session, report, options, result, failures, buffer, tracker) -> None:
    """共享迴圈結束後，把迴圈結果、資料庫失敗與中止狀態收斂成最終報告。"""
    _sync_loop_result(report, result)
    report.metrics = dict(getattr(result, "metrics", {}) or {})
    if not options.write_cache:
        # The shared loop still invokes a no-op callback to preserve its
        # generic contract; it must not be reported as a real cache write.
        report.cache_written = 0
    report.flagged = report.quality_rejected + report.flagged_twins
    report.db_written = report.written
    if failures["db_error"] or failures["db_stop"]:
        report.status = "FAILED"
        session.set_error()
        _log_db_failure(session, buffer, failures)
    else:
        report.status = "ABORTED" if failures["aborted"] else result.status
    report.batches = tracker.batches_done
    report.elapsed_sec = tracker.elapsed()
    if report.status == "DONE" and any(
        (
            report.quality_rejected,
            report.source_fallback,
            report.max_tokens_items,
            report.contract_failed_items,
            report.quality_retry_unresolved,
        )
    ):
        report.status = "DONE_WITH_WARNINGS"
    if report.status in ("FAILED", "ABORTED", "ALL_KEYS_EXHAUSTED"):
        session.set_error()  # 未完成不可記成 DONE（P2-5）
    if failures["aborted"]:
        _log(
            session,
            f"❌ 連續 {ABORT_AFTER_FAILURES} 筆都翻譯失敗，已中止（避免白白耗用額度與時間）。"
            "請檢查設定頁的 API Key 與模型名稱，並查看日誌中的「伺服器回應」了解原因；"
            "已翻成功的部分已寫入資料庫。",
            "error",
        )
    conflicts = _collect_replace_rule_conflicts()
    report.replace_rule_scan_ok = conflicts is not None
    report.replace_rule_conflict_details = conflicts or []
    report.replace_rule_conflicts = len(report.replace_rule_conflict_details)
    _write_quality_issue_file(session, report)
    _update_remaining(report)


def _batch_backend_line(
    message: str,
    report: TranslateReport,
    current: dict[str, int],
    previous: dict[str, int],
) -> str:
    """與畫面同一份計數的後台批次紀錄。"""
    cache_type = message.partition("(")[2].partition(")")[0]
    return (
        f"[BatchResult 批次結果] 第 {report.batch_no} 批｜類型 {cache_type}｜"
        f"AI 回傳 {current['ai_response'] - previous['ai_response']}｜"
        f"品質拒絕 {current['quality_rejected'] - previous['quality_rejected']}｜"
        f"回填原文 {current['source_fallback'] - previous['source_fallback']}｜"
        f"寫入資料庫 {current['written'] - previous['written']}｜"
        f"寫入快取 {current['cache_written'] - previous['cache_written']}｜"
        f"品質重試（候選／已修正／未解決） "
        f"{current['quality_retry_candidates'] - previous['quality_retry_candidates']}／"
        f"{current['quality_retry_fixed'] - previous['quality_retry_fixed']}／"
        f"{current['quality_retry_unresolved'] - previous['quality_retry_unresolved']}｜"
        f"品質重試配額失敗 "
        f"{current['quality_retry_quota_failed'] - previous['quality_retry_quota_failed']}｜"
        f"總進度 {report.ai_response + report.source_fallback}/{report.ai_items or report.candidates}"
    )


def _translation_event_sink(session, event: dict[str, Any]) -> None:
    """把一個共用批次事件轉成 TaskSession 與 app log 可讀的中文訊息。"""
    entry = format_batch_event_for_log(event)
    if entry is not None:
        _log(session, entry[1], entry[0])


def _translation_event_kwargs(
    session, lm_cfg: dict[str, Any], batch_total: int
) -> dict[str, Any]:
    """建立機翻共用批次事件所需的操作、模型、任務識別碼與安全事件 sink。"""
    return {
        "on_event": lambda event: _translation_event_sink(session, event),
        "task_id": str(getattr(session, "task_id", "") or ""),
        "operation": "translate",
        "provider": str(get_translation_provider() or ""),
        "model": str(
            lm_cfg.get("model") or lm_cfg.get("default_model") or "model-pool"
        ),
        "batch_total": batch_total,
    }


def _translation_fixed_input_tokens(lm_cfg: dict[str, Any]):
    """依模型設定決定是否提供固定輸入 token 的估算器。"""
    return (
        estimate_batch_fixed_input_tokens
        if lm_cfg.get("token_budget_enabled", True)
        else None
    )


def _translation_lm_cfg(lm_config: Any) -> dict[str, Any]:
    """從完整設定中取出 lm_translator 子設定；設定不是字典時回傳空字典。"""
    value = lm_config.get("lm_translator", {}) if isinstance(lm_config, dict) else {}
    return value if isinstance(value, dict) else {}


def _count_scope_remaining(db, options: TranslateOptions) -> int | None:
    """執行結束後整個範圍仍未翻譯的筆數（與預覽的「此範圍仍未翻譯」同一個查詢）。"""
    try:
        return count_scope_untranslated(
            db,
            options.version,
            options.mod_ids,
            options.kind,
            include_variants=options.include_variants,
        )
    except sqlite3.Error:
        logger.warning("Mod 資料庫機翻：讀取範圍內未翻譯筆數失敗", exc_info=True)
        return None


def _write_back_items(item: dict[str, Any], twins) -> list[WriteBackItem]:
    """通過品質檢查的代表條目，連同相同原文的同組條目，轉成以同一個譯文寫回的項目。"""
    source, text = item["source_text"], item["text"]
    return [
        WriteBackItem(item["_kind"], item["_mod_id"], item["path"], source, text),
        *(
            WriteBackItem(kind, mod_id, key, source, text)
            for _, kind, mod_id, key, _ in twins
        ),
    ]


def _translate_rows(
    session, db, options: TranslateOptions, report: TranslateReport, selected, cancelled
) -> None:
    """分批機翻並寫回；每批先檢查特殊字元，一致者才寫入（同組條目跟著代表條目寫入）。"""
    selection, locales, database = selected
    origin = DraftOrigin(database, options.version, locales or {})
    buffer: list[WriteBackItem] = []
    failures = {"streak": 0, "aborted": False, "db_error": "", "db_stop": False}
    last_batch_counts = dict.fromkeys(_BATCH_COUNT_KEYS, 0)

    def counted_cache_add(*args, **kwargs):
        receipt = add_to_cache_with_receipt(*args, **kwargs)
        if receipt.changed:  # 快取裡本來就有相同譯文時不算新寫入
            report.cache_written += 1
        return receipt.accepted

    def on_translated_item(item: dict[str, Any]) -> None:
        _count_quality_retry(report, item)
        if not item.get("_quality_checked") and not item.get("_untranslated"):
            issues = translation_issues(
                str(item.get("source_text") or ""),
                str(item.get("text") or ""),
                kind=item.get("_kind"),
                dialect=format_dialect_for_item(item),
            )
            if issues:
                item = {
                    **item,
                    "text": item.get("source_text", ""),
                    "_untranslated": True,
                    "_quality_rejected": True,
                    "_quality_translation_text": item.get("text", ""),
                    "_quality_issues": tuple(issues),
                }
        quality_rejected = bool(
            item.get("_quality_rejected") or item.get("_cache_rejected")
        )
        if quality_rejected:
            failures["streak"] = 0
            _record_quality_rejection(report, item, selection, origin)
            return
        if item.get("_untranslated"):
            report.source_fallback += 1
            if item.get("_fallback_reason") in _ITEM_SPECIFIC_FALLBACKS:
                return  # 單筆太長等個別項目的問題，不代表 API Key／模型設定有誤
            failures["streak"] += 1
            if failures["streak"] >= ABORT_AFTER_FAILURES:
                failures["aborted"] = True
            return
        failures["streak"] = 0
        report.translated += 1
        report.ai_response = report.translated
        # The shared loop owns the quality gate. Keep this callback focused on
        # DB write candidates so quality rejection cannot be mistaken for an
        # ordinary source fallback or validated twice.
        buffer.extend(
            _write_back_items(item, selection.twins_of(item.get("_entry_id")))
        )

    def flush() -> None:
        _flush_buffer(session, db, options.version, buffer, report, failures)

    def on_progress(progress: float, message: str, _eta: float) -> None:
        """更新機翻進度、批次摘要與即時報告，供畫面和後台共用。"""
        session.set_progress(progress)
        if message:
            if message.startswith("✅ 批次完成"):
                current = {key: getattr(report, key) for key in _BATCH_COUNT_KEYS}
                report.batch_no += 1
                ui_text = _batch_ui_line(message, report, current, last_batch_counts)
                backend_text = _batch_backend_line(
                    message, report, current, last_batch_counts
                )
                _log_split(session, ui_text, backend_text)
                last_batch_counts.update(current)
            else:
                _log(session, message)
        if tracker.update(round(progress * len(items))):
            _log(session, f"⏱ {tracker.line()}")
        _update_remaining(report)
        session.set_summary({**report.as_dict(), "live": tracker.live()})

    def translate_batch(batch, batch_total, *, event_callback=None):
        """每批送出前檢查資料庫失敗、取消與連續失敗中止狀態，再呼叫既有翻譯流程。"""
        if failures["db_error"]:
            failures["db_stop"] = True  # 因資料庫失敗而停止；之後補寫成功也不算整體完成
        if cancelled() or is_cancelled() or failures["aborted"] or failures["db_error"]:
            raise TaskCancelled()
        return invoke_translation_batch(
            translate_batch_smart, batch, batch_total, event_callback
        )

    items = _grouped_items(db, list(selection.rows), locales=locales)
    operation_id = str(getattr(session, "id", "") or id(session))
    _attach_translation_sessions(
        items, operation_id=operation_id, db=db, version=options.version
    )
    report.planned_batches = plan_batches(items)
    tracker = RunProgress(total=len(items), planned_batches=report.planned_batches)
    _log(session, tracker.start_line())
    # 第一批結束前也先給畫面即時資料（已用時間從開始就會跳動）
    session.set_summary({**report.as_dict(), "live": tracker.live()})
    lm_cfg = _translation_lm_cfg(load_config())
    fixed_input_tokens_for_batch = _translation_fixed_input_tokens(lm_cfg)
    with cancel_scope(cancelled):
        result = run_translator_skeleton(
            items,
            total_for_smart=len(items),
            translate_batch_smart=translate_batch,
            # Real provider requests are throttled by ModelQuotaRegistry.
            sleep_seconds_between_batches=0.0,
            write_new_cache=options.new_cache_shard,
            reload_cache=options.write_cache,
            cache_add=counted_cache_add if options.write_cache else _noop_cache,
            cache_save=save_translation_cache if options.write_cache else _noop_cache,
            fixed_input_tokens_for_batch=fixed_input_tokens_for_batch,
            hooks=TranslatorHooks(
                on_translated_item=on_translated_item,
                on_batch_flushed=flush,
                on_progress=on_progress,
                **_translation_event_kwargs(session, lm_cfg, report.planned_batches),
                initial_timings={"selection_ms": report.metrics.get("selection_ms", 0)},
            ),
        )
    flush()
    _settle_report(session, report, options, result, failures, buffer, tracker)
    if report.status in ("DONE", "DONE_WITH_WARNINGS"):
        # 取消、中止或資料庫錯誤時不再做整個範圍的計數（使用者在等它停下來）
        report.scope_remaining = _count_scope_remaining(db, options)
    _log_final_summary(session, report)
    _record_backend_summary(report)
    if result.last_error:
        _log(session, f"最後一次錯誤：{result.last_error}", "warning")
    session.set_summary(report.as_dict())


def run_moddb_translate_service(
    options: TranslateOptions,
    session,
    *,
    manage_session: bool = True,
    db_override=None,
) -> dict | None:
    """批次機翻資料庫未翻譯條目（背景執行；進度與日誌寫入 ``session``）。"""
    ensure_pipeline_logging()
    db = db_override
    owns_db = db_override is None

    def cancelled() -> bool:
        return bool(getattr(session, "cancel_requested", False))

    report = TranslateReport(dry_run=options.dry_run)
    try:
        if manage_session:
            session.start()
        UI_LOG_HANDLER.set_session(session)
        if owns_db:
            db = open_database(create=False)
        if db is None:
            _log(
                session,
                "[錯誤] 無法開啟 Mod 資料庫："
                + (database_problem() or "資料庫尚未建立，請先到「掃描匯入」建立"),
                "error",
            )
            session.set_error()
            return None
        scope = f"{len(options.mod_ids)} 個模組" if options.mod_ids else "全部模組"
        _log(
            session,
            f"開始{'預覽' if options.dry_run else '機翻'}：版本 {options.version}，"
            f"{scope}，單次上限送 AI {options.limit or '不限'} 筆",
        )
        selection_started = monotonic()
        selected = _select_rows(session, db, options, report)
        report.metrics["selection_ms"] = round((monotonic() - selection_started) * 1000)
        if selected is not None:
            _translate_rows(session, db, options, report, selected, cancelled)
    except Exception as exc:  # noqa: BLE001 - 背景任務：任何失敗都要回報到 session
        # 服務層要把例外狀態傳回呼叫端；否則共用流水線會把預設的
        # ``DONE`` 誤當成翻譯成功，只留下 UI log 而繼續輸出。
        report.status = "ERROR"
        report.metrics["error"] = f"{type(exc).__name__}: {exc}"
        logger.error(
            "Mod 資料庫機翻失敗（版本 %s）: %s\n%s",
            options.version,
            exc,
            traceback.format_exc(),
            extra={"ui_mirrored": True},
        )
        add_log_unmirrored(
            session,
            f"[致命錯誤] 機翻失敗：{exc}（詳細堆疊請看後台 log）",
            "error",
        )
        session.set_error()
    finally:
        if db is not None and owns_db:
            if not options.dry_run:
                warm_stats_quietly(db)
            db.close()
        UI_LOG_HANDLER.set_session(None)
        if manage_session:
            session.finish()
    return report.as_dict()
