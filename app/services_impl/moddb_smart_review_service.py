"""提供本地 ModDB 智慧校對的背景服務介面。"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from translation_tool.core.batch_events import (
    FORMATTED_BATCH_EVENT_KINDS,
    batch_event_level,
    format_batch_event,
)
from translation_tool.core.batch_timing import (
    format_duration as format_timing_duration,
)
from translation_tool.core.batch_timing import timing_seconds
from translation_tool.core.format_diagnostics import (
    FormatDiagnosticsResult,
    analyze_format_diagnostics,
)
from translation_tool.core.lm_config_rules import (
    get_translation_provider,
)
from translation_tool.translation_db import (
    SmartReviewCandidate,
    SmartReviewMark,
    SmartReviewRunResult,
    SmartReviewSnapshot,
    TranslationDB,
)
from translation_tool.translation_db.query_interrupt import QueryInterrupt
from translation_tool.translation_db.schema import SRC_AI
from translation_tool.translation_db.smart_review import (
    SMART_REVIEW_DEFAULT_BATCH_SIZE as _SMART_REVIEW_DEFAULT_BATCH_SIZE,
)
from translation_tool.translation_db.smart_review import (
    SMART_REVIEW_MANUAL_EDIT_STATUSES,
    resume_smart_review,
    run_smart_review,
)
from translation_tool.translation_db.smart_review import (
    SMART_REVIEW_MAX_BATCH_SIZE as _SMART_REVIEW_MAX_BATCH_SIZE,
)
from translation_tool.translation_db.smart_review_history import (
    REUSE_MAX_RUNS,
    SmartReviewHistoryStore,
)
from translation_tool.translation_db.smart_review_planner import (
    ReuseTargets,
    SmartReviewPlan,
    SmartReviewPlanInput,
    SmartReviewPlanMode,
    plan_new_smart_review,
)
from translation_tool.translation_db.smart_review_status import SmartReviewStatus
from translation_tool.utils.config_manager import get_smart_review_settings, load_config

SMART_REVIEW_DEFAULT_SOURCE = SRC_AI
SMART_REVIEW_DEFAULT_BATCH_SIZE = _SMART_REVIEW_DEFAULT_BATCH_SIZE
SMART_REVIEW_MAX_BATCH_SIZE = _SMART_REVIEW_MAX_BATCH_SIZE


@dataclass(frozen=True)
class SmartReviewBatchItemResult:
    """單筆批量審查的結果；保留 ordinal 供 UI 對應原候選。"""

    run_id: str
    ordinal: int
    key: str
    status: str
    error: str | None = None


@dataclass(frozen=True)
class SmartReviewBatchResult:
    """批量審查的部分成功結果與取消狀態。"""

    action: str
    requested: int
    processed: int
    cancelled: bool
    items: tuple[SmartReviewBatchItemResult, ...]

    def count(self, *statuses: str) -> int:
        """計算指定 service status 的筆數，讓 UI 不需理解資料庫細節。"""
        wanted = set(statuses)
        return sum(item.status in wanted for item in self.items)


def smart_review_format_diagnostics(
    source: str, translated: str, *, kind: str = "lang"
) -> FormatDiagnosticsResult:
    """回傳 ModDB 智慧校對使用的有界格式診斷結果。"""
    return analyze_format_diagnostics(source, translated, kind=kind)


def smart_review_model_options(config: dict | None = None) -> list[tuple[str, str]]:
    """依智慧校對提供者設定回傳可選模型，並保留目前設定的模型。"""
    cfg = load_config() if config is None else config
    lm_config = cfg.get("lm_translator", {})
    if not isinstance(lm_config, dict):
        return []

    provider = str(lm_config.get("provider") or "gemini").strip().lower()
    if provider == "chatgpt":
        model_name = str(lm_config.get("chatgpt_model") or "").strip()
        return [(model_name, model_name)] if model_name else []

    models = lm_config.get("models", {})
    if not isinstance(models, dict):
        return []

    options = [
        (str(name), str(name))
        for name, settings in models.items()
        if isinstance(settings, dict) and settings.get("enabled", False)
    ]
    preferred = "gemini-3.1-flash-lite"
    return sorted(options, key=lambda option: option[0] != preferred)


def _open(
    path: str | Path, priority: tuple[int, ...], *, readonly: bool
) -> TranslationDB:
    """以指定模式開啟資料庫，供智慧校對服務執行操作。"""
    return TranslationDB(path, priority=priority, readonly=readonly, create=False)


def preview_moddb_smart_review_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    *,
    version: str | None = None,
    mod_id: str | None = None,
    kind: str | None = None,
    effective_source: int | None = SRC_AI,
    review_status: str = "unreviewed",
    query: str | None = None,
    limit: int = 1000,
) -> list[SmartReviewSnapshot]:
    """從指定資料庫建立智慧校對預覽，不修改翻譯資料。"""
    db = _open(path, priority, readonly=True)
    try:
        return db.smart_review_candidates(
            version=version,
            mod_id=mod_id,
            kind=kind,
            effective_source=effective_source,
            review_status=review_status,
            query=query,
            limit=limit,
        )
    finally:
        db.close()


def _load_preview_history(
    db_path: str | Path,
    snapshots: list[SmartReviewSnapshot],
    plan_input: SmartReviewPlanInput,
    *,
    notify: Callable[[str], None],
) -> tuple[int, list[dict[str, Any]]]:
    """讀取快速預估所需的同版本 bounded history。"""
    if not plan_input.use_recent_history:
        return 0, []
    history = SmartReviewHistoryStore(db_path)

    def history_progress(run_count: int, candidate_count: int) -> None:
        notify(
            f"正在讀取第 {run_count} 份歷史 JSON…已讀取 {candidate_count:,} 筆候選。"
        )

    return history.recent_candidate_payloads(
        max_runs=REUSE_MAX_RUNS,
        version=plan_input.version,
        targets=ReuseTargets(
            snapshots,
            provider=plan_input.provider,
            model=plan_input.model,
            include_context=False,
        ),
        progress=history_progress,
    )


def _preview_plan_summary(
    plan: SmartReviewPlan,
    batch_size: int | None,
) -> dict[str, Any]:
    """將快速規劃轉成不混淆 actual AI 數量的服務摘要。"""
    settings = get_smart_review_settings()
    effective_batch_size = (
        int(batch_size)
        if batch_size is not None
        else int(settings["default_batch_size"])
    )
    summary = plan.summary(batch_size=effective_batch_size).as_dict()
    summary.update(
        {
            "estimated_to_process_count": summary.pop("to_process_count"),
            "estimated_batch_count": summary.pop("batch_count"),
            "applied_skipped_count": plan.applied_skipped_count,
            "no_change_skipped_count": plan.no_change_skipped_count,
        }
    )
    return summary


def preview_moddb_smart_review_plan_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    *,
    version: str | None = None,
    mod_id: str | None = None,
    kind: str | None = None,
    effective_source: int | None = SRC_AI,
    review_status: str = "unreviewed",
    query: str | None = None,
    limit: int = 1000,
    batch_size: int | None = None,
    use_recent_history: bool = True,
    skip_valid_history: bool = True,
    model: str | None = None,
    progress: Callable[[str], None] | None = None,
    interrupt: QueryInterrupt | None = None,
) -> dict[str, Any]:
    """回傳唯讀歷史規劃 KPI，不呼叫 provider。

    預估只讀取 CAS 欄位，不建立每筆完整 local context；真正執行仍由
    ``run_smart_review`` 建立完整 context。這讓預估保持快速，結果屬於可重用數量
    的估算，不能當作實際送出的精確數量；``progress`` 只回報階段與筆數，不包含
    候選內容。
    """
    notify = progress if callable(progress) else lambda _message: None
    plan_input = SmartReviewPlanInput(
        version=version,
        mod_id=mod_id,
        kind=kind,
        effective_source=effective_source,
        review_status=review_status,
        query=query,
        limit=limit,
        provider=get_translation_provider(),
        model=model,
        use_recent_history=use_recent_history,
        skip_valid_history=skip_valid_history,
    )
    db = _open(path, priority, readonly=True)
    if interrupt is not None:
        interrupt.attach(db._conn)
    try:
        if interrupt is not None:
            interrupt.raise_if_cancelled()
        notify("正在讀取目前符合範圍的候選…")
        snapshots = db.smart_review_candidates(
            **plan_input.candidate_kwargs(include_context=False)
        )
        notify(f"已讀取目前候選 {len(snapshots):,} 筆，正在讀取目前版本的歷史 JSON…")
        consulted, historical = _load_preview_history(
            db.path,
            snapshots,
            plan_input,
            notify=notify,
        )
        notify(
            f"已讀取 {consulted} 份歷史、{len(historical):,} 筆候選，正在比對可重用結果…"
        )
        plan = plan_new_smart_review(
            snapshots,
            historical,
            skip_valid_history=plan_input.skip_valid_history,
            history_runs_consulted=consulted,
            plan_input=plan_input,
            mode=SmartReviewPlanMode.FAST_ESTIMATE,
        )
        return _preview_plan_summary(plan, batch_size)
    finally:
        if interrupt is not None:
            interrupt.detach()
        db.close()


def preview_moddb_smart_review_resume_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
) -> dict[str, Any]:
    """讀取指定續跑批次的確認資料，不啟動 provider 或續跑流程。

    續跑只針對使用者點選的單一 ``run_id``；這個預覽不會重新掃描最近兩份
    歷史，也不會執行 ``prepare_resume``。真正送出前仍會由資料層重新驗證
    current snapshot 與 CAS，避免確認畫面期間的資料變更造成誤送。
    """
    db = _open(path, priority, readonly=True)
    try:
        history = SmartReviewHistoryStore(db.path)
        if not history.exists(run_id):
            raise ValueError("只有 JSON 歷史批次支援繼續未完成校對")
        run = db.get_smart_review_run(run_id)
        if run is None:
            raise ValueError("找不到智慧校對歷史批次")
        if str(run.get("status") or "") == "running":
            raise RuntimeError("智慧校對批次仍在執行中，不能重複啟動")
        breakdown = history.breakdown(run_id)
        status_counts = breakdown.get("status")
        if not isinstance(status_counts, dict):
            status_counts = {}
        normalized_counts = {
            str(status): int(count or 0) for status, count in status_counts.items()
        }
        selected_count = int(run.get("selected_count") or 0)
        processed_count = int(run.get("processed_count") or 0)
        pending_count = max(0, selected_count - processed_count)
        scope = run.get("scope")
        if not isinstance(scope, dict):
            scope = {}
        return {
            "run_id": str(run.get("id") or run_id),
            "status": str(run.get("status") or ""),
            "provider": str(run.get("provider") or ""),
            "model": str(run.get("model") or ""),
            "batch_size": int(run.get("batch_size") or 0),
            "requested_limit": int(run.get("requested_limit") or 0),
            "version": str(scope.get("version") or run.get("scope_version") or ""),
            "scope": dict(scope),
            "selected_count": selected_count,
            "processed_count": processed_count,
            "pending_count": pending_count,
            "status_counts": normalized_counts,
        }
    finally:
        db.close()


def run_moddb_smart_review_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    *,
    model_name: str,
    version: str | None = None,
    limit: int = 1000,
    batch_size: int | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    require_reviewed_reference: bool = False,
    prioritize_named_keys: bool = False,
    mod_id: str | None = None,
    kind: str | None = None,
    effective_source: int | None = SRC_AI,
    review_status: str = "unreviewed",
    query: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    task_id: str | None = None,
    use_recent_history: bool = False,
    skip_valid_history: bool = False,
    resume_run_id: str | None = None,
) -> SmartReviewRunResult:
    """從指定資料庫執行智慧校對並逐步回傳執行進度。"""
    cfg = load_config()
    lm_config = cfg.get("lm_translator", {}) if isinstance(cfg, dict) else {}
    if not isinstance(lm_config, dict):
        lm_config = {}
    if batch_size is None:
        batch_size = get_smart_review_settings(cfg)["default_batch_size"]
    provider = get_translation_provider()
    db = _open(path, priority, readonly=False)
    try:
        if resume_run_id:
            return resume_smart_review(
                db,
                run_id=resume_run_id,
                model_name=model_name,
                batch_size=batch_size,
                progress=progress,
                lm_config=lm_config,
                cancel_check=cancel_check,
                task_id=task_id,
            )
        return run_smart_review(
            db,
            model_name=model_name,
            # Gemini key selection/rotation belongs to the shared smart-review
            # runner; do not claim one key here and reuse it for every batch.
            api_key="",
            provider=provider,
            version=version,
            limit=limit,
            batch_size=batch_size,
            progress=progress,
            lm_config=lm_config,
            require_reviewed_reference=require_reviewed_reference,
            prioritize_named_keys=prioritize_named_keys,
            mod_id=mod_id,
            kind=kind,
            effective_source=effective_source,
            review_status=review_status,
            query=query,
            cancel_check=cancel_check,
            task_id=task_id,
            use_recent_history=use_recent_history,
            skip_valid_history=skip_valid_history,
        )
    finally:
        db.close()


def list_moddb_smart_review_candidates_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    *,
    status: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[SmartReviewCandidate]:
    """從指定資料庫列出智慧校對候選項目。"""
    db = _open(path, priority, readonly=True)
    try:
        return db.list_smart_review_candidates(
            run_id, status=status, limit=limit, offset=offset
        )
    finally:
        db.close()


def load_moddb_smart_review_candidate_page_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    *,
    status: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    known_total: int | None = None,
) -> tuple[int, list[SmartReviewCandidate]]:
    """在單次唯讀連線中取得候選總數與目前頁面的候選。"""
    db = _open(path, priority, readonly=True)
    try:
        return db.load_smart_review_candidate_page(
            run_id,
            status=status,
            limit=limit,
            offset=offset,
            known_total=known_total,
        )
    finally:
        db.close()


class SmartReviewReadSession:
    """同一個唯讀連線上的批次查詢；讓一次導覽操作只開一次資料庫。"""

    def __init__(self, db: TranslationDB) -> None:
        """包裝已開啟的唯讀資料庫。"""
        self._db = db

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """讀取批次資訊。"""
        return self._db.get_smart_review_run(run_id)

    def run_breakdown(self, run_id: str, *, error_limit: int = 5) -> dict[str, Any]:
        """讀取候選狀態分佈與最常見的驗證失敗原因。"""
        return self._db.smart_review_run_breakdown(run_id, error_limit=error_limit)

    def candidate_page(
        self,
        run_id: str,
        *,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        known_total: int | None = None,
    ) -> tuple[int, list[SmartReviewCandidate]]:
        """取得候選總數與指定範圍的候選。"""
        return self._db.load_smart_review_candidate_page(
            run_id,
            status=status,
            limit=limit,
            offset=offset,
            known_total=known_total,
        )


@contextmanager
def moddb_smart_review_read_session(
    path: str | Path, priority: tuple[int, ...]
) -> Iterator[SmartReviewReadSession]:
    """開啟一個唯讀連線供多次查詢共用，離開時關閉。"""
    db = _open(path, priority, readonly=True)
    try:
        yield SmartReviewReadSession(db)
    finally:
        db.close()


def count_moddb_smart_review_candidates_for_run_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    *,
    status: str | None = None,
) -> int:
    """計算指定智慧校對執行中的候選數量。"""
    db = _open(path, priority, readonly=True)
    try:
        return db.count_smart_review_candidates_for_run(run_id, status=status)
    finally:
        db.close()


def count_moddb_smart_review_candidates_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    *,
    version: str | None = None,
    mod_id: str | None = None,
    kind: str | None = None,
    effective_source: int | None = SRC_AI,
    review_status: str = "unreviewed",
    query: str | None = None,
    require_reviewed_reference: bool = False,
    interrupt: QueryInterrupt | None = None,
) -> int:
    """計算指定資料庫目前範圍內的智慧校對候選數量；``interrupt`` 讓過期的請求提早停止掃描。"""
    db = _open(path, priority, readonly=True)
    if interrupt is not None:
        interrupt.attach(db._conn)
    try:
        if interrupt is not None:
            interrupt.raise_if_cancelled()
        return db.count_smart_review_candidates(
            version=version,
            mod_id=mod_id,
            kind=kind,
            effective_source=effective_source,
            review_status=review_status,
            query=query,
            require_reviewed_reference=require_reviewed_reference,
        )
    finally:
        if interrupt is not None:
            interrupt.detach()
        db.close()


def get_moddb_smart_review_run_from_path(
    path: str | Path, priority: tuple[int, ...], run_id: str
) -> dict[str, Any] | None:
    """讀取指定資料庫中的智慧校對執行狀態。"""
    db = _open(path, priority, readonly=True)
    try:
        return db.get_smart_review_run(run_id)
    finally:
        db.close()


def get_moddb_smart_review_run_breakdown_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    *,
    error_limit: int = 5,
) -> dict[str, Any]:
    """讀取指定執行的候選狀態分佈與最常見的驗證失敗原因。"""
    db = _open(path, priority, readonly=True)
    try:
        return db.smart_review_run_breakdown(run_id, error_limit=error_limit)
    finally:
        db.close()


def list_moddb_smart_review_runs_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    *,
    limit: int = 20,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """從指定資料庫列出可重新開啟的智慧校對批次。"""
    db = _open(path, priority, readonly=True)
    try:
        return db.list_smart_review_runs(limit=limit, offset=offset)
    finally:
        db.close()


def save_moddb_smart_review_draft_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    ordinal: int,
    draft_zh_tw: str,
) -> str:
    """保存指定候選的人工智慧校對草稿，不直接改寫翻譯。"""
    db = _open(path, priority, readonly=False)
    try:
        return db.save_smart_review_draft(run_id, ordinal, draft_zh_tw)
    finally:
        db.close()


def apply_moddb_smart_review_candidate_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    ordinal: int,
    *,
    draft_zh_tw: str | None = None,
) -> str:
    """以 CAS 條件套用指定智慧校對候選。"""
    db = _open(path, priority, readonly=False)
    try:
        return db.apply_smart_review_candidate(run_id, ordinal, draft_zh_tw=draft_zh_tw)
    finally:
        db.close()


def realign_moddb_smart_review_candidate_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    ordinal: int,
) -> str:
    """把可人工編輯候選的快照對齊目前資料庫，不改狀態與翻譯。"""
    db = _open(path, priority, readonly=False)
    try:
        return db.realign_smart_review_candidate(run_id, ordinal)
    finally:
        db.close()


def apply_moddb_smart_review_manual_edit_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    ordinal: int,
    draft_zh_tw: str,
) -> str:
    """以人工編輯的譯文覆蓋套用候選（含已套用、無效、需補 context 等狀態）。"""
    db = _open(path, priority, readonly=False)
    try:
        return db.apply_smart_review_manual_edit(run_id, ordinal, draft_zh_tw)
    finally:
        db.close()


def reject_moddb_smart_review_candidate_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    run_id: str,
    ordinal: int,
) -> str:
    """拒絕指定智慧校對候選並保留目前翻譯。"""
    db = _open(path, priority, readonly=False)
    try:
        return db.reject_smart_review_candidate(run_id, ordinal)
    finally:
        db.close()


def _apply_moddb_smart_review_fast_batch(
    db: TranslationDB,
    selected: tuple[SmartReviewCandidate, ...],
    *,
    action: str,
    progress: Callable[[dict[str, Any]], None] | None,
    cancel_check: Callable[[], bool] | None,
) -> SmartReviewBatchResult | None:
    """使用資料層合併 JSON 寫入；舊版 SQLite-only 批次回傳 ``None``。"""
    if not selected or len({candidate.run_id for candidate in selected}) != 1:
        return None
    batch_apply = getattr(db, "apply_smart_review_candidate_batch", None)
    if not callable(batch_apply):
        return None
    results: list[SmartReviewBatchItemResult] = []
    selected_by_ordinal = {candidate.ordinal: candidate for candidate in selected}
    run_id = selected[0].run_id

    def make_item(
        batch_item: tuple[int, str, str | None],
    ) -> SmartReviewBatchItemResult:
        ordinal, status, error = batch_item
        candidate = selected_by_ordinal.get(ordinal)
        if candidate is None:
            raise ValueError(f"智慧校對批量結果含未知 ordinal：{ordinal}")
        return SmartReviewBatchItemResult(
            candidate.run_id,
            ordinal,
            candidate.key,
            status,
            error,
        )

    def fast_progress(
        _processed: int,
        _total: int,
        batch_item: tuple[int, str, str | None],
    ) -> None:
        item = make_item(batch_item)
        results.append(item)
        if progress is not None:
            progress(
                {
                    "processed": len(results),
                    "total": len(selected),
                    "item": item,
                }
            )

    fast_result = batch_apply(
        run_id,
        tuple(
            {
                "run_id": candidate.run_id,
                "ordinal": candidate.ordinal,
                "status": candidate.status,
                "draft_zh_tw": candidate.draft_zh_tw,
                "suggested_zh_tw": candidate.suggested_zh_tw,
            }
            for candidate in selected
        ),
        action=action,
        progress_cancel=cancel_check,
        progress=fast_progress,
    )
    if fast_result is None:
        return None
    fast_items, cancelled = fast_result
    # Reconstruct only for adapters that omit the progress callback.
    if len(results) != len(fast_items):
        results = [make_item(batch_item) for batch_item in fast_items]
    return SmartReviewBatchResult(
        action=action,
        requested=len(selected),
        processed=len(results),
        cancelled=cancelled,
        items=tuple(results),
    )


def _apply_moddb_smart_review_legacy_batch(
    db: TranslationDB,
    selected: tuple[SmartReviewCandidate, ...],
    *,
    action: str,
    progress: Callable[[dict[str, Any]], None] | None,
    cancel_check: Callable[[], bool] | None,
) -> tuple[list[SmartReviewBatchItemResult], bool]:
    """保留舊版 SQLite-only 批次的逐筆處理與部分成功語意。"""
    results: list[SmartReviewBatchItemResult] = []
    cancelled = False
    for index, candidate in enumerate(selected, start=1):
        if cancel_check is not None and cancel_check():
            cancelled = True
            break
        try:
            error = None
            if action == "apply":
                status = db.apply_smart_review_candidate(
                    candidate.run_id,
                    candidate.ordinal,
                    draft_zh_tw=candidate.draft_zh_tw,
                )
            elif action == "reject":
                status = db.reject_smart_review_candidate(
                    candidate.run_id, candidate.ordinal
                )
            else:
                status, error = _override_stale_smart_review_candidate(db, candidate)
            item = SmartReviewBatchItemResult(
                candidate.run_id,
                candidate.ordinal,
                candidate.key,
                str(status),
                error,
            )
        except Exception as exc:  # noqa: BLE001 - one bad candidate must not stop the batch
            item = SmartReviewBatchItemResult(
                candidate.run_id,
                candidate.ordinal,
                candidate.key,
                "error",
                str(exc) or type(exc).__name__,
            )
        results.append(item)
        if progress is not None:
            progress({"processed": index, "total": len(selected), "item": item})
    return results, cancelled


def apply_moddb_smart_review_batch_from_path(
    path: str | Path,
    priority: tuple[int, ...],
    candidates: Sequence[SmartReviewCandidate],
    *,
    action: str = "apply",
    progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> SmartReviewBatchResult:
    """在背景工作中處理一組候選，沿用單筆 CAS 與歷史規則。

    ``apply`` 與 ``reject`` 維持一般批量的安全語意；``override`` 是明確的過期覆蓋
    動作，只接受 stale 候選，先把 JSON 的目前譯文快照對齊資料庫現況，再沿用人工
    編輯的 CAS 路徑套用草稿／建議。JSON run 會在資料層共用一次歷史鎖並合併
    分片寫入；apply 以有界 SQLite transactions 搭配單筆 SAVEPOINT，讓大型批次
    不必為每筆候選重複取得寫入鎖與刷新 effective，同時仍可獨立略過 stale、格式
    問題或已人工審核資料。
    """
    if action not in {"apply", "reject", "override"}:
        raise ValueError(f"未知的智慧校對批量動作：{action}")
    selected = tuple(candidates)
    db = _open(path, priority, readonly=False)
    try:
        fast_result = _apply_moddb_smart_review_fast_batch(
            db,
            selected,
            action=action,
            progress=progress,
            cancel_check=cancel_check,
        )
        if fast_result is not None:
            return fast_result
        results, cancelled = _apply_moddb_smart_review_legacy_batch(
            db,
            selected,
            action=action,
            progress=progress,
            cancel_check=cancel_check,
        )
    finally:
        db.close()
    if not cancelled and cancel_check is not None:
        cancelled = bool(cancel_check())
    return SmartReviewBatchResult(
        action=action,
        requested=len(selected),
        processed=len(results),
        cancelled=cancelled,
        items=tuple(results),
    )


def _override_stale_smart_review_candidate(
    db: TranslationDB, candidate: SmartReviewCandidate
) -> tuple[str, str | None]:
    """以明確覆蓋語意處理一筆 stale JSON 候選。

    ``realign_smart_review_candidate`` 會在 JSON history lock 下把
    ``current_zh_tw`` 與其他 CAS snapshot 欄位更新成資料庫現況；接著人工編輯套用
    再以這份新快照做 CAS。兩個步驟不是跨 SQLite／JSON 的單一交易，但第二步仍會
    阻止對齊後再次變更的資料被覆蓋，且 SQLite audit 可供 JSON projection 對帳。
    """
    if candidate.status != SmartReviewStatus.STALE:
        return "not_stale", "候選狀態不是已過期"
    proposed = candidate.draft_zh_tw or candidate.suggested_zh_tw
    if not proposed or not proposed.strip():
        return "not_ready", "沒有可覆蓋的草稿或 AI 建議"

    aligned = db.realign_smart_review_candidate(candidate.run_id, candidate.ordinal)
    if aligned not in {"realigned", "unchanged"}:
        return str(aligned), "無法更新 JSON 目前譯文快照"

    status = db.apply_smart_review_manual_edit(
        candidate.run_id, candidate.ordinal, proposed
    )
    if status == "changed":
        return SmartReviewStatus.STALE, "對齊後資料庫再次變更"
    if status == "manual_reviewed":
        return "manual_reviewed", "目前譯文已人工審核，不進行批量覆蓋"
    return str(status), None


__all__ = [
    "FORMATTED_BATCH_EVENT_KINDS",
    "SMART_REVIEW_DEFAULT_BATCH_SIZE",
    "SMART_REVIEW_DEFAULT_SOURCE",
    "SMART_REVIEW_MANUAL_EDIT_STATUSES",
    "QueryInterrupt",
    "SmartReviewBatchItemResult",
    "SmartReviewBatchResult",
    "SmartReviewCandidate",
    "SmartReviewMark",
    "SmartReviewReadSession",
    "SmartReviewStatus",
    "apply_moddb_smart_review_batch_from_path",
    "apply_moddb_smart_review_candidate_from_path",
    "apply_moddb_smart_review_manual_edit_from_path",
    "batch_event_level",
    "count_moddb_smart_review_candidates_for_run_from_path",
    "count_moddb_smart_review_candidates_from_path",
    "format_batch_event",
    "format_timing_duration",
    "get_moddb_smart_review_run_breakdown_from_path",
    "get_moddb_smart_review_run_from_path",
    "list_moddb_smart_review_candidates_from_path",
    "list_moddb_smart_review_runs_from_path",
    "load_moddb_smart_review_candidate_page_from_path",
    "moddb_smart_review_read_session",
    "preview_moddb_smart_review_from_path",
    "preview_moddb_smart_review_plan_from_path",
    "preview_moddb_smart_review_resume_from_path",
    "realign_moddb_smart_review_candidate_from_path",
    "reject_moddb_smart_review_candidate_from_path",
    "run_moddb_smart_review_from_path",
    "save_moddb_smart_review_draft_from_path",
    "smart_review_format_diagnostics",
    "smart_review_model_options",
    "timing_seconds",
]
