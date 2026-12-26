"""智慧校對的批次執行流程：選取候選、逐批請求、驗證、保存並結算。

模型回應只會被保存成候選，不會直接寫入翻譯。本模組負責流程編排：

* 選出候選並建立 JSON 批次紀錄；
* 依自適應批次大小逐批向 provider 取得回應（``smart_review_request``）；
* 嚴格驗證回應並對 invalid 條目做一次修復（``smart_review_repair``）；
* 保存候選、結算計數與 metrics（``smart_review_run_state``）。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from translation_tool.core.common_batch_executor import CommonBatchExecutor
from translation_tool.translation_db.models import (
    SmartReviewRunResult,
    SmartReviewSnapshot,
)
from translation_tool.translation_db.schema import SRC_AI
from translation_tool.translation_db.smart_review_escalation import (
    adjacent_evidence_is_stale,
    escalate_needs_context_results,
)
from translation_tool.translation_db.smart_review_history import (
    REUSE_MAX_RUNS,
    SmartReviewHistoryStore,
)
from translation_tool.translation_db.smart_review_planner import (
    ReuseTargets,
    SmartReviewPlanInput,
    SmartReviewPlanMode,
    plan_new_smart_review,
)
from translation_tool.translation_db.smart_review_prompt import (
    SMART_REVIEW_SYSTEM_PROMPT,
    build_smart_review_payload,
    smart_review_response_schema,
    smart_review_system_prompt,
    trusted_non_default_locale,
)
from translation_tool.translation_db.smart_review_provider import (
    SmartReviewProviderSession,
    _next_smart_review_batch_size,
    _smart_review_estimated_input_tokens,
    _SmartReviewRetryRuntime,
)
from translation_tool.translation_db.smart_review_repair import repair_invalid_results
from translation_tool.translation_db.smart_review_request import request_batch_response
from translation_tool.translation_db.smart_review_run_state import (
    SmartReviewBatch,
    SmartReviewRunState,
    new_smart_review_metrics,
)
from translation_tool.translation_db.smart_review_status import SmartReviewStatus
from translation_tool.translation_db.smart_review_validation import (
    parse_smart_review_response,
)
from translation_tool.utils.cancellation import TaskCancelled, is_cancelled
from translation_tool.utils.config_manager import get_smart_review_settings


@dataclass
class _BatchCursor:
    """目前批次在候選清單中的位置與自適應批次大小。"""

    position: int
    current_size: int
    adaptive_size: int

    def shrink(self) -> bool:
        """以有界減半縮小目前批次；已無法再縮小時回傳 False。"""
        smaller = _next_smart_review_batch_size(self.current_size)
        if smaller < self.current_size:
            self.current_size = smaller
            self.adaptive_size = min(self.adaptive_size, smaller)
            return True
        return False


def _group_by_source_locale(
    snapshots: Sequence[SmartReviewSnapshot],
) -> Sequence[SmartReviewSnapshot]:
    """穩定地把相同來源語系的候選排在一起，讓每個請求只含單一語系。

    預設語系與 unknown 屬同一組且排最前；全為預設語系時順序不變。
    """
    order: dict[str | None, int] = {None: 0}
    for item in snapshots:
        order.setdefault(trusted_non_default_locale(item.source_locale), len(order))
    return sorted(
        snapshots,
        key=lambda item: order[trusted_non_default_locale(item.source_locale)],
    )


def _same_locale_run_length(
    snapshots: Sequence[SmartReviewSnapshot], position: int
) -> int:
    """回傳從 ``position`` 起連續屬於同一來源語系組的候選數。"""
    locale = trusted_non_default_locale(snapshots[position].source_locale)
    length = 1
    while (
        position + length < len(snapshots)
        and trusted_non_default_locale(snapshots[position + length].source_locale)
        == locale
    ):
        length += 1
    return length


def _planned_batch_count(
    snapshots: Sequence[SmartReviewSnapshot], batch_size: int
) -> int:
    """預估批數：每個來源語系組各自依批次大小進位（與實際分批相同的分組規則）。"""
    grouped = _group_by_source_locale(snapshots)
    batches, position = 0, 0
    while position < len(grouped):
        run = _same_locale_run_length(grouped, position)
        batches += (run + batch_size - 1) // batch_size
        position += run
    return max(1, batches)


class _SmartReviewBatchRunner:
    """依序處理所有候選批次；取消與失敗狀態記錄在 ``SmartReviewRunState``。"""

    def __init__(
        self,
        db: Any,
        session: SmartReviewProviderSession,
        state: SmartReviewRunState,
        snapshots: Sequence[SmartReviewSnapshot],
    ) -> None:
        self.db = db
        self.session = session
        self.state = state
        self.snapshots = _group_by_source_locale(snapshots)
        self._attempted_ordinals: set[int] = set()

    def _cancel_requested(self) -> bool:
        cancel_check = self.session.cancel_check
        return is_cancelled() or (cancel_check is not None and cancel_check())

    def run(self, batch_size: int) -> None:
        """處理所有批次，直到完成、被取消或 provider 要求中止。"""
        snapshots, state = self.snapshots, self.state
        cursor = _BatchCursor(position=0, current_size=0, adaptive_size=batch_size)
        batch_number = 0
        while cursor.position < len(snapshots):
            if self._cancel_requested():
                state.cancelled = True
                break
            cursor.current_size = min(
                cursor.adaptive_size,
                len(snapshots) - cursor.position,
                _same_locale_run_length(snapshots, cursor.position),
            )
            batch_number += 1
            batch_ctx = state.begin_batch(
                number=batch_number,
                size=cursor.current_size,
                ordinal_start=int(snapshots[cursor.position].ordinal),
                ordinal_end=int(
                    snapshots[
                        min(
                            len(snapshots) - 1,
                            cursor.position + cursor.current_size - 1,
                        )
                    ].ordinal
                ),
                provider=self.session.provider,
                model_name=self.session.model_name,
            )
            while self._run_batch_pass(cursor, batch_ctx):
                pass
            if state.cancelled:
                break

    def _run_batch_pass(
        self, cursor: _BatchCursor, batch_ctx: SmartReviewBatch
    ) -> bool:
        """對目前批次執行一輪請求與保存；回傳 True 代表縮小後需重新執行。"""
        from translation_tool.core.lm_translator_main import _batch_interval_seconds

        state, session = self.state, self.session
        if self._cancel_requested():
            state.cancelled = True
            return False
        batch = self.snapshots[cursor.position : cursor.position + cursor.current_size]
        batch_ctx.ordinal_end = int(batch[-1].ordinal)
        payload, response_schema, estimated_input = self._prepare_request(
            batch, batch_ctx
        )
        budget = session.input_token_budget
        if budget is not None and estimated_input > budget:
            return self._reject_over_budget_batch(cursor, batch_ctx, batch)

        retry_runtime = _SmartReviewRetryRuntime(
            provider=session.provider,
            batch_interval_sec=_batch_interval_seconds(session.lm_config),
        )
        outcome = request_batch_response(
            session,
            state,
            batch_ctx,
            batch,
            payload,
            response_schema,
            retry_runtime,
            cursor.current_size,
        )
        attempted = (
            {
                int(item.ordinal)
                for item in batch
                if int(item.ordinal) not in self._attempted_ordinals
            }
            if outcome.request_started
            else set()
        )
        if attempted:
            self._attempted_ordinals.update(attempted)
            state.metrics["actual_ai_count"] = int(
                state.metrics.get("actual_ai_count") or 0
            ) + len(attempted)
        if state.cancelled:
            return False
        if outcome.request_failed:
            self._finish_failed_request(
                cursor, batch_ctx, batch, abort_remaining=outcome.abort_remaining
            )
            if outcome.stop_reason:
                state.stop_reason = outcome.stop_reason
                state.metrics["stop_reason"] = outcome.stop_reason
            return False
        if outcome.shrink_requested and cursor.shrink():
            state.bump("shrink_count")
            return True
        results = self._parse_response(outcome.raw, batch, cursor, batch_ctx)
        if results is None:
            return True
        results = repair_invalid_results(
            session,
            state,
            batch_ctx,
            batch,
            results,
            retry_runtime,
            outcome.attempt,
        )
        results = escalate_needs_context_results(
            self.db,
            session,
            state,
            batch_ctx,
            batch,
            results,
            retry_runtime,
            outcome.attempt,
        )
        self._persist_results(results, batch_ctx)
        self._count_results(results, batch_ctx)
        self._finish_batch(cursor, batch_ctx, batch)
        return False

    def _prepare_request(
        self, batch: Sequence[SmartReviewSnapshot], batch_ctx: SmartReviewBatch
    ) -> tuple[dict[str, Any], dict[str, Any], float]:
        """組裝請求 payload／schema 並估算完整輸入 token。"""
        state = self.state
        preparation_started = time.monotonic()
        payload = build_smart_review_payload(batch)
        response_schema = smart_review_response_schema(
            [str(item.ordinal) for item in batch]
        )
        estimated_input = _smart_review_estimated_input_tokens(
            payload,
            response_schema,
            smart_review_system_prompt(SMART_REVIEW_SYSTEM_PROMPT, batch),
        )
        state.metrics["last_estimated_input_tokens"] = round(estimated_input, 2)
        preparation_seconds = time.monotonic() - preparation_started
        state.add_timing_seconds(batch_ctx, "prompt_build_ms", preparation_seconds)
        return payload, response_schema, estimated_input

    def _reject_over_budget_batch(
        self,
        cursor: _BatchCursor,
        batch_ctx: SmartReviewBatch,
        batch: Sequence[SmartReviewSnapshot],
    ) -> bool:
        """輸入超過預算：能縮小就縮小重試，否則把整批標為請求失敗。"""
        state = self.state
        if cursor.current_size > 1 and cursor.shrink():
            state.bump("input_budget_shrink_count")
            state.bump("shrink_count")
            return True
        state.bump("input_budget_exceeded_count", len(batch))
        batch_ctx.actual_count = len(batch)
        state.mark_request_failure(
            [item.ordinal for item in batch],
            error_code="request_failed:input_budget_exceeded",
        )
        state.counts.processed += len(batch)
        cursor.position += len(batch)
        state.complete_batch(batch_ctx, "input_budget_exceeded")
        return False

    def _finish_failed_request(
        self,
        cursor: _BatchCursor,
        batch_ctx: SmartReviewBatch,
        batch: Sequence[SmartReviewSnapshot],
        *,
        abort_remaining: bool,
    ) -> None:
        """請求失敗：只結算實際送出的批次，未送出候選保留 pending。"""
        state = self.state
        state.counts.processed += len(batch)
        cursor.position += len(batch)
        # abort_remaining 只控制是否繼續送下一批；未送出的項目不是失敗，
        # 必須維持 pending 才能由同一 run 的「繼續未完成校對」重試。
        if abort_remaining:
            cursor.position = len(self.snapshots)
        batch_ctx.actual_count = len(batch)
        state.complete_batch(batch_ctx, SmartReviewStatus.REQUEST_FAILED)

    def _parse_response(
        self,
        raw: str,
        batch: Sequence[SmartReviewSnapshot],
        cursor: _BatchCursor,
        batch_ctx: SmartReviewBatch,
    ) -> list[dict[str, Any]] | None:
        """嚴格解析回應；結構錯誤時優先縮小批次（回傳 None 代表需重試）。"""
        state = self.state
        parse_started = time.monotonic()
        try:
            return parse_smart_review_response(raw, batch)
        except Exception as exc:  # noqa: BLE001 - response contract class
            if cursor.current_size > 1 and cursor.shrink():
                state.bump("shrink_count")
                state.bump("response_invalid_count")
                return None
            state.bump("response_invalid_count", len(batch))
            return [
                {
                    "id": str(item.ordinal),
                    "validation_error": f"response_invalid:{type(exc).__name__}",
                }
                for item in batch
            ]
        finally:
            parse_seconds = time.monotonic() - parse_started
            state.add_timing_seconds(batch_ctx, "response_parse_ms", parse_seconds)

    def _persist_results(
        self, results: list[dict[str, Any]], batch_ctx: SmartReviewBatch
    ) -> None:
        """把候選結果寫入批次紀錄並累計寫入耗時。"""
        state = self.state
        write_started = time.monotonic()
        try:
            self.db.record_smart_review_results(state.run_id, results)
        finally:
            write_seconds = time.monotonic() - write_started
            state.add_timing_seconds(batch_ctx, "history_write_ms", write_seconds)
            state.add_timing_seconds(batch_ctx, "commit_ms", write_seconds)

    def _count_results(
        self, results: list[dict[str, Any]], batch_ctx: SmartReviewBatch
    ) -> None:
        """依驗證結果與 decision 更新有效／無效與各決策計數。"""
        state, counts = self.state, self.state.counts
        validation_started = time.monotonic()
        for result in results:
            if result.get("validation_error"):
                counts.invalid += 1
                reason = str(result["validation_error"])[:160]
                batch_ctx.validation_errors[reason] = (
                    batch_ctx.validation_errors.get(reason, 0) + 1
                )
                validation_errors = state.metrics["validation_errors"]
                validation_errors[reason] = int(validation_errors.get(reason, 0)) + 1
                continue
            counts.valid += 1
            if result["decision"] == "no_change":
                counts.no_change += 1
            elif result["decision"] == "suggest_revision":
                counts.suggestions += 1
            else:
                counts.needs_context += 1
        state.add_timing_seconds(
            batch_ctx, "validation_ms", time.monotonic() - validation_started
        )

    def _finish_batch(
        self,
        cursor: _BatchCursor,
        batch_ctx: SmartReviewBatch,
        batch: Sequence[SmartReviewSnapshot],
    ) -> None:
        """批次完成：前進游標並回報完成事件。"""
        self.state.counts.processed += len(batch)
        cursor.position += len(batch)
        # 不在這裡縮小自適應批次大小：``current_size`` 可能只是因為語系分組或剩餘筆數而變短，
        # 不是失敗。真正的縮小（超過輸入預算、回應被截斷或結構錯誤）由 ``_BatchCursor.shrink``
        # 負責，它已經會同步縮小 ``adaptive_size``。
        batch_ctx.actual_count = len(batch)
        self.state.complete_batch(batch_ctx, "completed")


def _initial_run_metrics(
    session: SmartReviewProviderSession,
    initial_metrics: dict[str, Any] | None,
) -> dict[str, Any]:
    """建立新 run 的 metrics，並保留續跑時已保存的 metrics。"""
    metrics = new_smart_review_metrics(input_token_budget=session.input_token_budget)
    if isinstance(initial_metrics, dict):
        metrics.update(initial_metrics)
    return metrics


def _resume_progress(
    existing_run_id: str | None,
    initial_counts: dict[str, int] | None,
    snapshots: Sequence[SmartReviewSnapshot],
) -> tuple[int, int]:
    """回傳續跑的既有處理數與本次待處理數。"""
    if existing_run_id is None:
        return 0, 0
    processed = (
        int(initial_counts.get("processed") or 0)
        if isinstance(initial_counts, dict)
        else 0
    )
    return processed, len(snapshots)


def _report_preparation(
    progress: Callable[[dict[str, Any]], None] | None,
    *,
    phase: str,
    message: str,
    run_id: str | None = None,
    **counts: int,
) -> None:
    """回報選取／續跑準備階段；只傳送聚合數字，不逐筆喚醒 UI。"""
    if progress is None:
        return
    snapshot: dict[str, Any] = {
        "phase": phase,
        "status": "running",
        "message": message,
    }
    if run_id:
        snapshot["run_id"] = run_id
    snapshot.update({key: int(value) for key, value in counts.items()})
    progress(snapshot)


def _restore_initial_counts(
    state: SmartReviewRunState,
    initial_counts: dict[str, int] | None,
) -> None:
    """將歷史 run 的計數欄位套回目前狀態。"""
    if not initial_counts:
        return
    for key, value in initial_counts.items():
        if hasattr(state.counts, key):
            setattr(state.counts, key, int(value))


def _restore_reused_result(
    state: SmartReviewRunState,
    history: SmartReviewHistoryStore,
    run_id: str,
    result: dict[str, Any],
) -> None:
    """恢復單筆歷史重用結果的計數與人工狀態。"""
    state.counts.processed += 1
    state.counts.valid += 1
    counter = {
        "no_change": "no_change",
        "suggest_revision": "suggestions",
    }.get(result.get("decision"), "needs_context")
    setattr(state.counts, counter, getattr(state.counts, counter) + 1)
    reused_status = str(result.get("reused_status") or "")
    if reused_status not in {
        SmartReviewStatus.APPLIED,
        SmartReviewStatus.REJECTED,
    }:
        return
    history.update_candidate(
        run_id,
        int(result["id"]),
        status=reused_status,
        ai_status=result.get("reused_ai_status"),
        applied_batch=result.get("reused_applied_batch"),
        applied_at=result.get("reused_applied_at"),
    )


def _restore_reused_results(
    db: Any,
    run_id: str,
    state: SmartReviewRunState,
    reused_results: Sequence[dict[str, Any]],
) -> None:
    """將歷史重用結果寫入新 run，並保留原人工投影。"""
    if not reused_results:
        return
    db.record_smart_review_results(run_id, reused_results)
    history = SmartReviewHistoryStore(db.path)
    for result in reused_results:
        _restore_reused_result(state, history, run_id, result)


def _update_run_metrics(
    state: SmartReviewRunState,
    snapshots: Sequence[SmartReviewSnapshot],
    reused_results: Sequence[dict[str, Any]],
    history_runs_consulted: int,
    existing_run_id: str | None,
) -> None:
    """更新新 run 或續跑的規劃統計。"""
    reused_count = (
        len(reused_results)
        if existing_run_id is None
        else int(state.metrics.get("reused_count") or 0)
    )
    consulted = (
        int(history_runs_consulted)
        if existing_run_id is None
        else int(state.metrics.get("history_runs_consulted") or 0)
    )
    state.metrics.update(
        {
            "actual_ai_count": int(state.metrics.get("actual_ai_count") or 0),
            "planned_ai_count": len(snapshots),
            "reused_count": reused_count,
            "history_runs_consulted": consulted,
            "not_attempted_count": 0,
        }
    )


def _open_run_state(
    db: Any,
    session: SmartReviewProviderSession,
    snapshots: Sequence[SmartReviewSnapshot],
    *,
    batch_size: int,
    limit: int,
    version: str | None,
    scope: dict[str, Any],
    task_id: str | None,
    progress: Callable[[dict[str, Any]], None] | None,
    workflow_started: float,
    selection_started: float,
    selection_seconds: float,
    selected_count: int | None = None,
    reused_results: Sequence[dict[str, Any]] = (),
    history_runs_consulted: int = 0,
    record_snapshots: Sequence[SmartReviewSnapshot] | None = None,
    existing_run_id: str | None = None,
    initial_counts: dict[str, int] | None = None,
    initial_metrics: dict[str, Any] | None = None,
) -> SmartReviewRunState:
    """建立批次紀錄與共用執行器，並回報 ``selection_complete``。"""
    resume_processed, resume_pending = _resume_progress(
        existing_run_id, initial_counts, snapshots
    )
    planning_started = time.monotonic()
    planned_batch_count = _planned_batch_count(snapshots, batch_size)
    planning_seconds = round(time.monotonic() - planning_started, 3)
    run_record_started = time.monotonic()
    run_id = existing_run_id or db.create_smart_review_run(
        snapshots if record_snapshots is None else record_snapshots,
        provider=session.provider,
        model=session.model_name,
        version=version,
        requested_limit=limit,
        batch_size=batch_size,
        scope=scope,
    )
    run_record_seconds = round(time.monotonic() - run_record_started, 3)
    executor = CommonBatchExecutor(
        operation="smart_review",
        provider=session.provider,
        model=session.model_name,
        task_id=task_id,
        run_id=run_id,
        cancel_check=session.cancel_check,
    )
    executor.add_timing(
        "setup_ms", max(0.0, selection_started - workflow_started) * 1000
    )
    executor.add_timing("selection_ms", selection_seconds * 1000)
    executor.add_timing("planning_ms", planning_seconds * 1000)
    # 建立 run record 的耗時只記在 run_record_ms；history_write_ms 專指批次結果寫入歷史。
    executor.add_timing("run_record_ms", run_record_seconds * 1000)
    session.configure_limits()
    state = SmartReviewRunState(
        db=db,
        run_id=run_id,
        executor=executor,
        selected_count=(len(snapshots) if selected_count is None else selected_count),
        planned_batch_count=planned_batch_count,
        progress=progress,
        metrics=_initial_run_metrics(session, initial_metrics),
        started=workflow_started,
        resume_baseline_processed=resume_processed,
        resume_pending_total=resume_pending,
    )
    _restore_initial_counts(state, initial_counts)
    _restore_reused_results(db, run_id, state, reused_results)
    _update_run_metrics(
        state,
        snapshots,
        reused_results,
        history_runs_consulted,
        existing_run_id,
    )
    state.report_progress(
        phase="selection_complete",
        message=(
            "執行批次已建立，開始送出第一批…"
            if snapshots
            else "執行批次已建立，沒有需要送出的候選。"
        ),
        timing={
            "selection_ms": round(selection_seconds * 1000),
            "planning_ms": round(planning_seconds * 1000),
            "run_record_ms": round(run_record_seconds * 1000),
        },
        # 讓畫面的「範圍搜尋完成」摘要讀得到規劃筆數與歷史重用筆數
        metrics=state.metrics,
    )
    return state


def _finish_run(
    db: Any,
    session: SmartReviewProviderSession,
    state: SmartReviewRunState,
    snapshots: Sequence[SmartReviewSnapshot],
) -> SmartReviewRunResult:
    """正常結束（含被取消）時結算狀態並回傳執行結果。"""
    counts = state.counts
    if state.cancelled:
        db.mark_smart_review_pending_cancelled(state.run_id)
    history = SmartReviewHistoryStore(db.path)
    if history.exists(state.run_id):
        candidates = history.list_candidates(state.run_id)
        state.metrics["pending_review_count"] = sum(
            item.status in {SmartReviewStatus.READY, SmartReviewStatus.NEEDS_CONTEXT}
            for item in candidates
        )
        state.metrics["not_attempted_count"] = sum(
            item.status == SmartReviewStatus.PENDING
            or (
                item.status == SmartReviewStatus.CANCELLED
                and item.validation_error != "excluded_from_scope"
            )
            for item in candidates
        )
    state.metrics["actual_ai_count"] = int(state.metrics.get("actual_ai_count") or 0)
    status = (
        SmartReviewStatus.CANCELLED
        if state.cancelled
        else "partial"
        if counts.request_errors
        else "completed"
    )
    state.close_run(status, include_outcome_counts=True)
    return SmartReviewRunResult(
        run_id=state.run_id,
        provider=session.provider,
        model=session.model_name,
        selected_count=state.selected_count,
        processed_count=counts.processed,
        valid_count=counts.valid,
        invalid_count=counts.invalid,
        request_error_count=counts.request_errors,
        no_change_count=counts.no_change,
        suggestion_count=counts.suggestions,
        needs_context_count=counts.needs_context,
        metrics=state.metrics,
        status=status,
        stop_reason=state.stop_reason,
    )


def run_smart_review(
    db,
    *,
    model_name: str,
    api_key: str,
    provider: str = "gemini",
    version: str | None = None,
    limit: int = 1000,
    batch_size: int | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    lm_config: dict[str, Any] | None = None,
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
) -> SmartReviewRunResult:
    """執行有界的 AI 智慧校對，只保存候選，不直接寫入翻譯。"""
    if not model_name.strip():
        raise ValueError("smart review 必須指定模型")
    workflow_started = time.monotonic()
    lm_config = lm_config if isinstance(lm_config, dict) else {}
    smart_review_settings = get_smart_review_settings()
    if batch_size is None:
        batch_size = smart_review_settings["default_batch_size"]
    session = SmartReviewProviderSession.open(
        provider=provider,
        model_name=model_name,
        api_key=api_key,
        lm_config=lm_config,
        cancel_check=cancel_check,
    )
    _report_preparation(
        progress,
        phase="candidate_loading",
        message="正在讀取目前符合範圍的候選…",
    )
    selection_started = time.monotonic()
    plan_input = SmartReviewPlanInput(
        version=version,
        mod_id=mod_id,
        kind=kind,
        effective_source=effective_source,
        review_status=review_status,
        query=query,
        limit=limit,
        provider=provider,
        model=model_name,
        use_recent_history=use_recent_history,
        skip_valid_history=skip_valid_history,
        require_reviewed_reference=require_reviewed_reference,
        prioritize_named_keys=prioritize_named_keys,
    )
    snapshots = db.smart_review_candidates(
        **plan_input.candidate_kwargs(include_context=True)
    )
    selection_seconds = round(time.monotonic() - selection_started, 3)
    history_runs_consulted = 0
    historical_candidates: list[dict[str, Any]] = []
    _report_preparation(
        progress,
        phase="candidate_loaded",
        message=(
            f"已讀取目前候選 {len(snapshots):,} 筆，"
            + (
                "正在讀取目前版本的歷史 JSON…"
                if plan_input.use_recent_history
                else "正在建立精確執行計畫…"
            )
        ),
        selected=len(snapshots),
    )
    if plan_input.use_recent_history:

        def history_progress(run_count: int, candidate_count: int) -> None:
            _report_preparation(
                progress,
                phase="history_loading",
                message=(
                    f"正在讀取第 {run_count} 份歷史 JSON…"
                    f"已讀取 {candidate_count:,} 筆候選。"
                ),
                selected=len(snapshots),
            )

        history_runs_consulted, historical_candidates = SmartReviewHistoryStore(
            db.path
        ).recent_candidate_payloads(
            max_runs=REUSE_MAX_RUNS,
            version=plan_input.version,
            targets=ReuseTargets(
                snapshots,
                provider=plan_input.provider,
                model=plan_input.model,
                include_context=True,
            ),
            progress=history_progress,
        )
    _report_preparation(
        progress,
        phase="planning",
        message=(
            f"已讀取 {history_runs_consulted} 份歷史、"
            f"{len(historical_candidates):,} 筆候選，正在建立精確執行計畫…"
            if plan_input.use_recent_history
            else "正在建立精確執行計畫…"
        ),
        selected=len(snapshots),
    )
    plan = plan_new_smart_review(
        snapshots,
        historical_candidates,
        skip_valid_history=plan_input.skip_valid_history,
        history_runs_consulted=history_runs_consulted,
        plan_input=plan_input,
        mode=SmartReviewPlanMode.EXACT_EXECUTION,
        evidence_is_stale=partial(adjacent_evidence_is_stale, db),
    )
    batch_size = max(
        1,
        min(int(batch_size), smart_review_settings["max_batch_size"]),
    )
    _report_preparation(
        progress,
        phase="run_initializing",
        message=(f"執行計畫完成：共 {len(plan.selected):,} 筆，正在建立執行批次…"),
        selected=len(plan.selected),
    )
    state = _open_run_state(
        db,
        session,
        plan.to_process,
        batch_size=batch_size,
        limit=limit,
        version=version,
        scope=plan_input.scope(),
        task_id=task_id,
        progress=progress,
        workflow_started=workflow_started,
        selection_started=selection_started,
        selection_seconds=selection_seconds,
        selected_count=len(plan.selected),
        reused_results=plan.reused_results,
        history_runs_consulted=plan.history_runs_consulted,
        record_snapshots=plan.selected,
        initial_metrics={
            "plan_mode": plan.mode.value,
            "applied_skipped_count": plan.applied_skipped_count,
            "no_change_skipped_count": plan.no_change_skipped_count,
            "pending_review_count": plan.pending_review_count,
            "invalidated_by_manual_edit_count": plan.invalidated_count,
            "rules_changed_count": plan.rules_changed_count,
        },
    )
    try:
        _SmartReviewBatchRunner(db, session, state, plan.to_process).run(batch_size)
    except TaskCancelled:
        state.cancelled = True
    except BaseException:
        state.close_run("failed", include_outcome_counts=False)
        raise
    return _finish_run(db, session, state, plan.selected)


def _load_resume_preview(db: Any, run_id: str) -> dict[str, Any]:
    """讀取並驗證續跑所需的歷史批次摘要。"""
    history = SmartReviewHistoryStore(db.path)
    if not history.exists(run_id):
        raise ValueError("只有 JSON 歷史批次支援同一 run 復原")
    run_preview = history.get_run(run_id)
    if run_preview is None:
        raise ValueError("找不到智慧校對歷史批次")
    if str(run_preview.get("status") or "") == "running":
        raise RuntimeError("智慧校對批次仍在執行中，不能重複啟動")
    return run_preview


def _resolve_resume_options(
    run_preview: dict[str, Any],
    model_name: str | None,
    provider: str | None,
    batch_size: int | None,
) -> tuple[str, str, int]:
    """將使用者覆寫值與歷史批次設定合併成有界執行選項。"""
    resolved_model = str(model_name or run_preview.get("model") or "").strip()
    resolved_provider = str(run_preview.get("provider") or provider or "gemini").strip()
    if not resolved_model:
        raise ValueError("智慧校對歷史批次沒有可恢復的模型")
    settings = get_smart_review_settings()
    requested_batch_size = (
        batch_size
        if batch_size is not None
        else run_preview.get("batch_size") or settings["default_batch_size"]
    )
    bounded_batch_size = max(
        1,
        min(int(requested_batch_size), settings["max_batch_size"]),
    )
    return resolved_model, resolved_provider, bounded_batch_size


def _prepare_resume_candidates(
    db: Any,
    run_id: str,
    progress: Callable[[dict[str, Any]], None] | None,
) -> tuple[list[SmartReviewSnapshot], dict[str, int], dict[str, Any]]:
    """準備續跑候選並讓 store 回報聚合的 context 驗證階段。"""
    _report_preparation(
        progress,
        phase="resume_loading",
        message="正在讀取續跑歷史並驗證最新 context…",
        run_id=run_id,
    )
    return db.prepare_smart_review_resume(run_id, progress=progress)


def resume_smart_review(
    db,
    *,
    run_id: str,
    api_key: str = "",
    model_name: str | None = None,
    batch_size: int | None = None,
    provider: str | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    lm_config: dict[str, Any] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    task_id: str | None = None,
) -> SmartReviewRunResult:
    """在原 run_id 上繼續 pending／失敗／人工變更後需重試的候選。"""
    workflow_started = time.monotonic()
    run_preview = _load_resume_preview(db, run_id)
    resolved_model, resolved_provider, batch_size = _resolve_resume_options(
        run_preview,
        model_name,
        provider,
        batch_size,
    )
    lm_config = lm_config if isinstance(lm_config, dict) else {}
    session = SmartReviewProviderSession.open(
        provider=resolved_provider,
        model_name=resolved_model,
        api_key=api_key,
        lm_config=lm_config,
        cancel_check=cancel_check,
    )
    snapshots, initial_counts, run = _prepare_resume_candidates(db, run_id, progress)
    scope = run.get("scope") if isinstance(run.get("scope"), dict) else {}
    selected_count = int(run.get("selected_count") or 0)
    selected_count = max(selected_count, len(snapshots))
    _report_preparation(
        progress,
        phase="resume_run_initializing",
        message=(
            f"續跑範圍確認完成：原批次 {selected_count:,} 筆、"
            f"本次待處理 {len(snapshots):,} 筆，正在建立執行批次…"
        ),
        run_id=run_id,
        selected=selected_count,
        processed=int(initial_counts.get("processed") or 0),
        valid=int(initial_counts.get("valid") or 0),
        invalid=int(initial_counts.get("invalid") or 0),
        request_errors=int(initial_counts.get("request_errors") or 0),
        resume_baseline_processed=int(initial_counts.get("processed") or 0),
        resume_pending_total=len(snapshots),
    )
    state = _open_run_state(
        db,
        session,
        snapshots,
        batch_size=batch_size,
        limit=int(run.get("requested_limit") or selected_count),
        version=scope.get("version") or run.get("scope_version"),
        scope=scope,
        task_id=task_id,
        progress=progress,
        workflow_started=workflow_started,
        selection_started=workflow_started,
        selection_seconds=0.0,
        selected_count=selected_count,
        existing_run_id=run_id,
        initial_counts=initial_counts,
        initial_metrics=run.get("metrics")
        if isinstance(run.get("metrics"), dict)
        else None,
    )
    try:
        _SmartReviewBatchRunner(db, session, state, snapshots).run(batch_size)
    except TaskCancelled:
        state.cancelled = True
    except BaseException:
        state.stop_reason = "interrupted"
        state.metrics["stop_reason"] = "interrupted"
        state.close_run("interrupted", include_outcome_counts=False)
        raise
    return _finish_run(db, session, state, snapshots)
