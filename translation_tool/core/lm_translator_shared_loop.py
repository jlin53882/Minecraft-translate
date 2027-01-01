"""translation_tool/core/lm_translator_shared_loop.py 模組。

用途：翻譯迴圈的控制與流程管理功能。
維護注意：本檔案的函式 docstring 用於維護說明，不代表行為變更。
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from translation_tool.core.common_batch_executor import CommonBatchExecutor
from translation_tool.core.lm_batch_budget import (
    is_item_oversized,
    profile_for_cache_type,
    select_batch_size,
)
from translation_tool.core.lm_batch_planner import next_batch
from translation_tool.core.lm_format_policy import lost_link_issues
from translation_tool.core.lm_translator_shared_cache import (
    CacheRule,
    cache_quality_issues,
    cache_storage_text,
    get_default_cache_rules,
    restore_cache_hit_text,
)
from translation_tool.core.provider_prompts import capped_batch_size
from translation_tool.utils.cache_manager import (
    add_to_cache,
    reload_translation_cache,
    save_translation_cache,
)
from translation_tool.utils.cancellation import TaskCancelled, is_cancelled
from translation_tool.utils.config_manager import load_config
from translation_tool.utils.config_schema import get_default
from translation_tool.utils.log_unit import log_error, log_info, log_warning
from translation_tool.utils.redaction import redact_text


def invoke_translation_batch(
    translate_batch_smart,
    batch: list[dict[str, Any]],
    total: int | None,
    event_callback=None,
):
    """呼叫翻譯入口，依其簽名傳入 ``total`` 與 telemetry callback。

    - ``total`` 預設以位置參數傳入；只有宣告為 keyword-only 的 ``total`` 才用關鍵字傳入。
    - 有 callback 但入口不接受 ``event_callback`` 時（舊測試替身），退回只傳 batch／total，
      並記一則警告：這批的等待與重試統計不會有 provider 事件。
    """
    kwargs: dict[str, Any] = {}
    args: tuple[Any, ...] = (batch, total)
    try:
        parameters = inspect.signature(translate_batch_smart).parameters
    except (TypeError, ValueError):
        parameters = {}
    total_parameter = parameters.get("total")
    if (
        total_parameter is not None
        and total_parameter.kind is inspect.Parameter.KEYWORD_ONLY
    ):
        args, kwargs = (batch,), {"total": total}
    if event_callback is not None:
        accepts_callback = "event_callback" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        if accepts_callback:
            kwargs["event_callback"] = event_callback
        else:
            log_warning(
                "[SharedLM] 翻譯入口不接受 event_callback，這批的 provider 等待事件不會被記錄"
            )
    return translate_batch_smart(*args, **kwargs)


def _call_translate_batch(
    translate_batch_smart,
    batch: list[dict[str, Any]],
    total: int | None,
    event_callback,
):
    """呼叫共用翻譯入口，保留主迴圈原有的內部命名。"""
    return invoke_translation_batch(
        translate_batch_smart,
        batch,
        total,
        event_callback,
    )


@dataclass
class TranslateLoopResult:
    """翻譯任務結束後的統計資料。"""

    status: str
    processed: int
    total: int
    completed_calls: int
    elapsed_sec: float
    exhausted: bool
    last_error: str | None = None
    ai_response: int = 0
    cache_written: int = 0
    source_fallback: int = 0
    quality_rejected: int = 0
    untranslated: int = 0
    max_tokens_items: int = 0
    contract_failed_items: int = 0
    oversized_items: int = 0
    quality_retry_candidates: int = 0
    quality_retry_fixed: int = 0
    quality_retry_unresolved: int = 0
    quality_retry_quota_failed: int = 0
    contract_errors: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


def _is_valid_result(it: Any) -> bool:
    """結果需為 dict 且含字串型別的 path / text / source_text。"""
    return (
        isinstance(it, dict)
        and isinstance(it.get("path"), str)
        and isinstance(it.get("text"), str)
        and isinstance(it.get("source_text"), str)
    )


def _split_blank_items(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, list[int]]:
    """分出可翻譯項目、「文字為空或只有空白」的項目數，以及可翻譯項目在原清單的位置。

    位置供 checkpoint 算出「原清單中尚未處理的起點」：略過的空白項目可能夾在待翻譯項目之間，
    不能拿已處理筆數當原清單的切片位置。

    空白判斷與引擎入口 ``_validate_batch_items`` 一致。缺少 ``text`` 欄位的項目是
    資料結構錯誤，不在這裡吞掉，交給後續流程回報失敗。
    """
    translatable: list[dict[str, Any]] = []
    positions: list[int] = []
    blank = 0
    for index, item in enumerate(items):
        text = item.get("text") if isinstance(item, dict) else None
        if isinstance(text, str) and not text.strip():
            blank += 1
        else:
            translatable.append(item)
            positions.append(index)
    if blank:
        log_info(f"[SharedLM] 略過 {blank} 筆沒有可翻譯內容（空白原文）的項目")
    return translatable, blank, positions


def _quality_issues_for_cache(it: dict[str, Any]) -> list[str]:
    """Run the shared quality gate before any plugin can write translation cache."""
    text = str(it.get("text") or "")
    return [
        *cache_quality_issues(it, text),
        *lost_link_issues(it, restore_cache_hit_text(it)),
    ]


def _lm_config() -> dict[str, Any]:
    """目前的 lm_translator 設定（設定不是 dict 時回傳空 dict）。"""
    cfg = load_config()
    lm_cfg = (cfg or {}).get("lm_translator", {}) if isinstance(cfg, dict) else {}
    return lm_cfg if isinstance(lm_cfg, dict) else {}


_CACHE_TYPE_SIZE_KEYS = {
    "ftbquests": "ftb",
    "kubejs": "kubejs",
    "patchouli": "patchouli",
    "md": "md",
}


def _get_default_batch_size(
    cache_type: str, batch_size_by_type: dict[str, int] | None
) -> int:
    """根據 cache type 從設定檔查詢對應的批次大小，若未設定則回傳該類型的預設值。"""
    if batch_size_by_type and cache_type in batch_size_by_type:
        return int(batch_size_by_type[cache_type])

    lm_cfg = _lm_config()
    suffix = _CACHE_TYPE_SIZE_KEYS.get(cache_type, "lang")
    default = get_default(f"lm_translator.initial_batch_size_{suffix}")
    size = int(lm_cfg.get(f"initial_batch_size_{suffix}", default) or default)
    return capped_batch_size(size, lm_cfg, profile_for_cache_type(cache_type))


def translate_items_with_cache_loop(
    items_to_translate: list[dict[str, Any]],
    *,
    total_for_smart: int | None = None,
    translate_batch_smart: Callable[
        [list[dict[str, Any]], int | None],
        tuple[list[dict[str, Any]] | None, str],
    ],
    batch_size_by_type: dict[str, int] | None = None,
    write_new_cache: bool = True,
    on_translated_item: Callable[[dict[str, Any]], None] | None = None,
    on_batch_flushed: Callable[[], None] | None = None,
    on_batch_checkpoint: Callable[[dict[str, Any]], None] | None = None,
    on_progress: Callable[[float, str, float], None] | None = None,
    event_sink: Callable[[dict[str, Any]], None] | None = None,
    event_task_id: str | None = None,
    event_run_id: str | None = None,
    event_operation: str = "translate",
    event_provider: str = "",
    event_model: str = "",
    event_batch_total: int = 0,
    initial_timings: Mapping[str, float] | None = None,
    cache_rules: dict[str, CacheRule] | None = None,
    sleep_seconds_between_batches: float | None = None,
    reload_cache: bool = True,
    cache_add: Callable[..., bool] | None = None,
    cache_save: Callable[..., bool] | None = None,
    fixed_input_tokens_for_batch: Callable[[list[dict[str, Any]]], float] | None = None,
) -> TranslateLoopResult:
    """執行翻譯主迴圈，分批呼叫翻譯 API、寫入快取、回報進度與 ETA，支援中斷與額度耗盡處理。"""
    if cache_rules is None:
        cache_rules = get_default_cache_rules()
    cache_add = cache_add or add_to_cache
    cache_save = cache_save or save_translation_cache

    # 如果未指定 sleep_seconds_between_batches，從 config 讀取
    if sleep_seconds_between_batches is None:
        sleep_seconds_between_batches = (
            load_config()
            .get("lm_translator", {})
            .get("rate_limit", {})
            .get(
                "sleep_seconds_between_batches",
                get_default("lm_translator.rate_limit.sleep_seconds_between_batches"),
            )
        )

    if reload_cache:
        reload_translation_cache()
        log_info("[Translator Gen]: 重新載入快取完成")
    start_time = time.monotonic()

    total = (
        int(total_for_smart)
        if isinstance(total_for_smart, int) and total_for_smart > 0
        else len(items_to_translate)
    )
    # 沒有可翻譯內容（空白原文）的項目不能送進引擎：引擎會悄悄濾掉它們，
    # 造成結果與批次位置錯位，或整批被濾空而被誤判為失敗。這裡先排除並計為未翻譯。
    remaining, blank_skipped, remaining_positions = _split_blank_items(
        items_to_translate
    )
    processed = blank_skipped
    completed_calls = 0
    last_error: str | None = None
    exhausted = False

    ai_response = 0
    cache_written_count = 0
    source_fallback = blank_skipped
    quality_rejected = 0
    untranslated = blank_skipped
    max_tokens_items = 0
    contract_failed_items = 0
    oversized_items = 0
    quality_retry_candidates = 0
    quality_retry_fixed = 0
    quality_retry_unresolved = 0
    quality_retry_quota_failed = 0
    contract_errors: list[str] = []
    executor = CommonBatchExecutor(
        operation=event_operation,
        provider=event_provider,
        model=event_model,
        task_id=event_task_id,
        run_id=event_run_id,
        event_sink=event_sink,
        cancel_check=is_cancelled,
    )
    for field_name, elapsed_ms in (initial_timings or {}).items():
        executor.add_timing(field_name, elapsed_ms)
    run_event_finished = False

    def make_result(status: str) -> TranslateLoopResult:
        """把單筆翻譯結果整理成共用迴圈使用的結果字典。"""
        nonlocal run_event_finished
        if not run_event_finished:
            executor.finish(status=status)
            run_event_finished = True
        return TranslateLoopResult(
            status=status,
            processed=processed,
            total=total,
            completed_calls=completed_calls,
            elapsed_sec=time.monotonic() - start_time,
            exhausted=exhausted,
            last_error=last_error,
            ai_response=ai_response,
            cache_written=cache_written_count,
            source_fallback=source_fallback,
            quality_rejected=quality_rejected,
            untranslated=untranslated,
            max_tokens_items=max_tokens_items,
            contract_failed_items=contract_failed_items,
            oversized_items=oversized_items,
            quality_retry_candidates=quality_retry_candidates,
            quality_retry_fixed=quality_retry_fixed,
            quality_retry_unresolved=quality_retry_unresolved,
            quality_retry_quota_failed=quality_retry_quota_failed,
            contract_errors=list(contract_errors),
            metrics=executor.metrics_snapshot(),
        )

    def emit_progress(msg: str) -> None:
        """將目前進度、批次訊息與預估剩餘時間交給 progress callback。"""
        if on_progress is None:
            return
        try:
            progress = min(processed / max(total, 1), 1.0)
            elapsed = time.monotonic() - start_time
            if processed > 0 and elapsed > 0:
                speed = processed / elapsed
                eta_sec = (total - processed) / speed
            else:
                eta_sec = 0.0
            on_progress(progress, msg, eta_sec)
        except Exception as e:  # noqa: BLE001
            log_info(f"[SharedLM] 進度回報失敗: {redact_text(e)}")

    emit_progress("🚀 [SharedLM] 準備開始翻譯工作...")

    def cancelled_result() -> TranslateLoopResult:
        """建立取消狀態的迴圈結果，並回報尚未處理的項目數。"""
        emit_progress(
            f"⏹ 已取消翻譯，剩餘 {len(remaining)} 筆未翻譯（已完成的批次已寫入快取）"
        )
        return make_result("CANCELLED")

    batch_index = 0
    while remaining:
        # 取消檢查點：在批次之間停止，已完成的批次照常保留
        if is_cancelled():
            return cancelled_result()
        planning_started = time.monotonic()
        batch, cache_type = next_batch(
            remaining,
            lm_cfg=_lm_config(),
            batch_size_for_type=lambda value: _get_default_batch_size(
                value, batch_size_by_type
            ),
            fixed_input_tokens_for_batch=fixed_input_tokens_for_batch,
            select_size=select_batch_size,
        )
        executor.add_timing("planning_ms", (time.monotonic() - planning_started) * 1000)
        batch_index += 1
        batch_handle = executor.begin_batch(
            batch_index=batch_index,
            batch_total=max(event_batch_total, batch_index),
            batch_size=len(batch),
            selected_count=total,
            processed_count=processed,
            cache_type=cache_type,
        )
        batch_api_before = executor.metrics.api_ms
        batch_parse_before = executor.metrics.response_parse_ms
        batch_validation_before = executor.metrics.validation_ms
        batch_commit_before = executor.metrics.commit_ms

        # 單筆超限直接回填的政策只屬於 Mod DB（有 _batch_group）；其他管線維持原行為。
        oversized = (
            len(batch) == 1
            and "_batch_group" in batch[0]
            and is_item_oversized(batch[0], _lm_config())
        )
        if oversized:
            oversized_items += 1
            original = batch[0]
            source = original.get("source_text", original.get("text"))
            translated = [
                {
                    **original,
                    "text": source if isinstance(source, str) else "",
                    "_untranslated": True,
                    "_fallback_reason": "oversized_item",
                }
            ]
            status = "OVERSIZED_ITEM"
        else:
            batch_handle.attempt_start(expected_count=len(batch), max_attempts=0)
            try:
                with batch_handle.timed_request() as request:
                    translated, status = _call_translate_batch(
                        translate_batch_smart,
                        batch,
                        total_for_smart,
                        batch_handle.forward_provider_event,
                    )
            except TaskCancelled:
                # 等待 API 限流時被取消
                batch_handle.emit("cancelled", status="cancelled")
                batch_handle.complete(
                    status="cancelled", processed_count=processed, actual_count=0
                )
                return cancelled_result()
            except Exception as e:  # noqa: BLE001
                last_error = redact_text(e)
                batch_handle.attempt_failure(e, will_retry=False)
                batch_handle.complete(
                    status="failed", processed_count=processed, actual_count=0
                )
                # 堆疊只寫後台（經 RedactingFormatter 遮蔽機密）；畫面顯示一行摘要
                log_error(f"[SharedLM] 翻譯發生異常: {last_error}", exc_info=True)
                emit_progress(f"❌ [SharedLM] 翻譯發生異常: {last_error}")
                return make_result("FAILED")
            else:
                batch_handle.attempt_success(
                    elapsed_ms=request.api_ms,
                    http_status=200,
                    expected_count=len(batch),
                    actual_count=len(translated or []),
                    request_elapsed_ms=request.request_ms,
                    retry_wait_ms=request.wait_ms,
                )
            completed_calls += 1
        parse_started = time.monotonic()
        safe_translated = list(translated or [])[: len(batch)]
        status_upper = str(status or "").upper()
        if status_upper == "CANCELLED" and not safe_translated:
            batch_handle.emit("cancelled", status="cancelled")
            batch_handle.complete(
                status="cancelled", processed_count=processed, actual_count=0
            )
            return cancelled_result()
        batch_handle.add_timing(
            "response_parse_ms", (time.monotonic() - parse_started) * 1000
        )
        actual_processed_in_this_batch = 0
        untranslated_fallback = 0
        malformed_fallback = 0
        cache_write_failed = False
        cache_item_write_ms = 0.0

        # 對應契約：translate_batch_smart 依輸入順序回傳，第 i 筆結果對應 batch[i]；
        # 未完成時只回傳前綴（剩下的留在 remaining 下一輪重送）。
        # 格式無效的結果不可靜默丟棄：以 batch[i] 原文回填並標記 _untranslated，
        # 輸出仍完整、不寫入快取，且計入 processed，讓 DONE 時 processed == total。
        processing_started = time.monotonic()
        for position, it in enumerate(safe_translated):
            original = batch[position]
            if not _is_valid_result(it):
                fallback_src = original.get("source_text", original.get("text"))
                it = {
                    **original,
                    "text": fallback_src if isinstance(fallback_src, str) else "",
                    "_untranslated": True,
                }
                if not _is_valid_result(it):
                    # 原始項目本身缺欄位：無法輸出也無法快取，不能算完成
                    last_error = f"批次第 {position} 筆缺少 path/source_text，無法回填"
                    emit_progress(f"❌ [SharedLM] {last_error}")
                    batch_handle.complete(
                        status="failed",
                        processed_count=processed,
                        actual_count=actual_processed_in_this_batch,
                    )
                    return make_result("FAILED")
                malformed_fallback += 1
                it["_fallback_reason"] = "response_contract"

            pth = it["path"]
            txt = it["text"]
            src = it["source_text"]
            ctype = str(it.get("cache_type") or cache_type)

            actual_processed_in_this_batch += 1
            processed += 1

            # 回填原文的項目沒有 AI 譯文，不做品質檢查（否則會被誤標成品質拒絕）
            issues = [] if it.get("_untranslated") else _quality_issues_for_cache(it)
            if issues:
                # 格式不合格仍要把 AI 譯文交給上層人工檢視；只有真正的
                # 原文回填才標記 _untranslated。這也讓 Mod DB 能正確累計
                # flagged，並保留原始 AI 譯文供校對。
                it = {
                    **it,
                    "_cache_rejected": True,
                    "_quality_rejected": True,
                    "_quality_translation_text": txt,
                    "_fallback_reason": "quality_rejection",
                    "_quality_issues": tuple(issues),
                }
            if "_batch_group" in it:
                it = {**it, "_quality_checked": True}

            if it.get("_quality_retry_candidate"):
                quality_retry_candidates += 1
            if it.get("_quality_retry_fixed"):
                quality_retry_fixed += 1
            if it.get("_quality_retry_unresolved"):
                quality_retry_unresolved += 1
            if it.get("_quality_retry_quota_failed"):
                quality_retry_quota_failed += 1
            if it.get("_quality_rejected") or it.get("_cache_rejected"):
                quality_rejected += 1
                ai_response += 1
            elif it.get("_untranslated") or it.get("_cache_rejected"):
                source_fallback += 1
            else:
                ai_response += 1
            if it.get("_untranslated") or it.get("_cache_rejected"):
                untranslated += 1
            reason = str(it.get("_fallback_reason") or "")
            if reason == "max_tokens":
                max_tokens_items += 1
            if reason == "response_contract":
                contract_failed_items += 1
            contract_error = it.get("_contract_error")
            if isinstance(contract_error, str) and contract_error:
                contract_errors.append(contract_error)

            if on_translated_item is not None:
                try:
                    on_translated_item(it)
                except Exception as e:  # noqa: BLE001
                    log_info(f"[SharedLM] 處理翻譯結果失敗: {redact_text(e)}")

            if it.get("_untranslated") or it.get("_cache_rejected"):
                # 原文回填或格式不合格的結果保留在輸出，但不寫入快取。
                untranslated_fallback += 1
                continue

            rule = cache_rules.get(ctype) or CacheRule("path|source_text")
            cache_identity = {"path": pth, "source_text": src}
            for identity_field in (
                "source_locale",
                "pack_scope",
                "_entry_id",
                "_mod_id",
                "mod_id",
            ):
                if identity_field in it:
                    cache_identity[identity_field] = it[identity_field]
            cache_key = rule.make_key(cache_identity)
            cache_started = time.monotonic()
            try:
                cache_written = cache_add(ctype, cache_key, src, cache_storage_text(it))
                if cache_written is False:
                    cache_write_failed = True
                    last_error = f"快取寫入被拒絕：{ctype}:{cache_key}"
                    log_info(f"[SharedLM] {last_error}")
                else:
                    cache_written_count += 1
            except Exception as e:  # noqa: BLE001
                cache_write_failed = True
                last_error = f"新增快取失敗: {redact_text(e)}"
                log_info(f"[SharedLM] {last_error}")
            finally:
                cache_item_write_ms += (time.monotonic() - cache_started) * 1000

        processing_ms = (time.monotonic() - processing_started) * 1000
        batch_handle.add_timing(
            "validation_ms", max(0.0, processing_ms - cache_item_write_ms)
        )
        batch_handle.add_timing("commit_ms", cache_item_write_ms)

        if untranslated_fallback:
            log_info(
                f"[SharedLM] {untranslated_fallback} 筆未寫入快取（來源回填或品質檢查拒絕）",
                # Mod DB 的畫面已有單行批次摘要，後台才記這則詳細訊息。
                extra={"ui_mirrored": True} if "_batch_group" in batch[0] else None,
            )
        if malformed_fallback:
            last_error = f"{malformed_fallback} 筆回傳格式無效，已回填原文且未翻譯"

        # 切片位置 == 已處理的前綴長度（每筆回傳都已處理或回填），不會錯位。
        remaining = remaining[len(safe_translated) :]
        remaining_positions = remaining_positions[len(safe_translated) :]

        save_ok = True
        save_started = time.monotonic()
        try:
            save_result = cache_save(cache_type, write_new_shard=write_new_cache)
            save_ok = save_result is not False
        except Exception as e:  # noqa: BLE001
            save_ok = False
            last_error = f"儲存快取失敗: {redact_text(e)}"
            log_info(f"[SharedLM] {last_error}")
        finally:
            batch_handle.add_timing(
                "commit_ms", (time.monotonic() - save_started) * 1000
            )

        if not save_ok:
            cache_write_failed = True
            last_error = last_error or f"快取 {cache_type} 儲存失敗"

        if on_batch_flushed is not None:
            flush_started = time.monotonic()
            try:
                on_batch_flushed()
            except Exception as e:  # noqa: BLE001
                log_info(f"[SharedLM] 批次刷新回調失敗: {redact_text(e)}")
            finally:
                batch_handle.add_timing(
                    "commit_ms", (time.monotonic() - flush_started) * 1000
                )

        if cache_write_failed:
            # 只有快取 durable 之後才算完成的批次：checkpoint 不得領先快取，否則重開後
            # checkpoint 宣稱完成、快取卻沒有這批，已翻譯的項目會被重新送 API（#151）。
            # 輸出檔已在上面寫出；checkpoint 維持上一個 durable 批次的狀態。
            emit_progress(f"❌ [SharedLM] {last_error}")
            batch_handle.complete(
                status="failed",
                processed_count=processed,
                actual_count=actual_processed_in_this_batch,
            )
            return make_result("FAILED")

        if on_batch_checkpoint is not None:
            checkpoint_failed = False
            try:
                on_batch_checkpoint(
                    {
                        "cache_type": cache_type,
                        "processed": processed,
                        # 原清單中尚未處理的起點；略過的空白項目夾在中間時與 processed 不同。
                        "resume_index": (
                            remaining_positions[0]
                            if remaining_positions
                            else len(items_to_translate)
                        ),
                        "total": total,
                        "completed_calls": completed_calls,
                        "status": status,
                        "ai_response": ai_response,
                        "cache_written": cache_written_count,
                        "source_fallback": source_fallback,
                        "quality_rejected": quality_rejected,
                        "untranslated": untranslated,
                        "max_tokens_items": max_tokens_items,
                        "contract_failed_items": contract_failed_items,
                        "oversized_items": oversized_items,
                    }
                )
            except Exception as e:  # noqa: BLE001
                checkpoint_failed = True
                last_error = f"checkpoint 寫入失敗: {redact_text(e)}"
                log_info(f"[SharedLM] {last_error}")

            if checkpoint_failed:
                emit_progress(f"❌ [SharedLM] {last_error}")
                batch_handle.complete(
                    status="failed",
                    processed_count=processed,
                    actual_count=actual_processed_in_this_batch,
                )
                return make_result("FAILED")

        emit_progress(
            f"✅ 批次完成 ({cache_type}) | 成功: {actual_processed_in_this_batch} | 總進度: {processed}/{total}"
        )

        batch_handle.complete(
            status=(status or "completed").upper(),
            processed_count=processed,
            actual_count=actual_processed_in_this_batch,
            api_ms=executor.metrics.api_ms - batch_api_before,
            response_parse_ms=executor.metrics.response_parse_ms - batch_parse_before,
            validation_ms=executor.metrics.validation_ms - batch_validation_before,
            commit_ms=executor.metrics.commit_ms - batch_commit_before,
            retry_count=batch_handle.retry_count,
        )

        st = status_upper
        if st == "CANCELLED":
            return cancelled_result()

        if st == "ALL_KEYS_EXHAUSTED":
            exhausted = True
            emit_progress("⚠️ [SharedLM] API 額度用盡，停止工作。")
            break

        if st in ("FAILED", "FATAL", "ERROR"):
            last_error = f"API 回傳失敗狀態: {status}"
            emit_progress(f"❌ [SharedLM] 終止: {last_error}")
            return make_result("FAILED")

        if sleep_seconds_between_batches > 0:
            # This parameter remains for callers that inject a non-provider
            # translator. Real providers pass 0 and use the shared scheduler.
            from translation_tool.utils.cancellation import interruptible_sleep

            interruptible_sleep(sleep_seconds_between_batches)

        if actual_processed_in_this_batch == 0:
            last_error = f"此批次未能翻譯任何內容 (Status: {status})"
            emit_progress(f"❌ [SharedLM] {last_error}")
            return make_result("FAILED")

    final_status = "ALL_KEYS_EXHAUSTED" if exhausted else "DONE"
    emit_progress(f"🏁 任務結束 | 狀態: {final_status}")

    return make_result(final_status)
