"""Flet 任務邊界：執行 KubeJS／FTB Quests 共用模組包流程。"""

from __future__ import annotations

import logging
import traceback

from app.services_impl.moddb_service import open_database_for_output
from app.services_impl.moddb_translate_drafts import plain_summary
from app.services_impl.moddb_translate_service import (
    TranslateOptions,
    run_moddb_translate_service,
)
from app.tasks.task_session import add_log_unmirrored
from translation_tool.translation_db.pack_pipeline import (
    PackPipelineOptions,
    discover_pack_candidates,
    run_pack_pipeline,
)
from translation_tool.utils.cancellation import TaskCancelled
from translation_tool.utils.config_manager import load_config

logger = logging.getLogger(__name__)


def _empty_translation_report(*, dry_run: bool) -> dict[str, bool | int | str]:
    """回傳沒有候選時仍帶有完整執行模式的翻譯報告。"""
    return {
        "status": "DONE",
        "dry_run": dry_run,
        "candidates": 0,
        "planned_batches": 0,
    }


def get_pack_read_zh_cn_default() -> bool:
    """取得 KubeJS／FTB 流水線「讀取 zh_cn」開關的預設值。"""
    return bool(load_config().get("translator", {}).get("pack_read_zh_cn", True))


def discover_kubejs_ftb_pack_candidates(source: str) -> list[str]:
    """Expose bounded pack-root discovery through the application service layer."""
    return discover_pack_candidates(source)


def _pack_translation_runner(target_version: str, use_translation_db: bool):
    """流水線的 LM 翻譯階段：只翻譯本次來源涉及的 mod；資料庫設定關閉時略過。"""

    def translate_pack_missing(current_db, result, pipeline_options, task_session):
        mod_ids = tuple(sorted({item.mod_id for item in result.items if item.mod_id}))
        if not mod_ids or not use_translation_db:
            return _empty_translation_report(dry_run=pipeline_options.dry_run)
        summary = run_moddb_translate_service(
            TranslateOptions(
                version=target_version,
                mod_ids=mod_ids,
                limit=0,
                dry_run=pipeline_options.dry_run,
                write_cache=not pipeline_options.dry_run,
            ),
            task_session,
            manage_session=False,
            db_override=current_db,
        )
        return plain_summary(summary)

    return translate_pack_missing


def run_kubejs_ftb_pipeline_service(
    source: str,
    version: str,
    session,
    *,
    output_root: str | None = None,
    scan_mode: str = "full",
    include_kubejs: bool = True,
    include_ftb: bool = True,
    dry_run: bool = True,
    publish: bool = False,
    pack_root: str | None = None,
    translate_missing: bool = False,
    translation_version: str | None = None,
    use_translation_db: bool = True,
    read_zh_cn: bool = True,
    allow_partial: bool = False,
):
    """以既有 TaskSession 執行一次可取消的來源／DB／overlay run。

    ``translation_version`` 是 LM 翻譯寫入的資料庫目標版本；未指定時沿用遊戲版本。
    ``allow_partial=True`` 時略過有問題的目標檔，其餘發布到 ``<output_root>-partial``。
    ``use_translation_db=False`` 時不執行 LM 翻譯（Mod 資料庫設定為關閉）。
    """
    db = None
    try:
        session.start()
        # 預覽必須從 SQLite 層使用唯讀連線；``create=False`` 只保證不新建
        # 檔案，並不能阻止初始化、索引或優先序同步在連線時寫入資料庫。
        db = open_database_for_output(create=not dry_run, readonly=dry_run)
        if db is None and not dry_run:
            raise RuntimeError("無法開啟目前設定的 ModDB")
        options = PackPipelineOptions(
            version=version,
            scan_mode=scan_mode,
            include_kubejs=include_kubejs,
            include_ftb=include_ftb,
            dry_run=dry_run,
            publish=publish,
            output_root=output_root,
            translate_missing=translate_missing,
            read_zh_cn=read_zh_cn,
            allow_partial=allow_partial,
        )

        translation_runner = (
            _pack_translation_runner(translation_version or version, use_translation_db)
            if translate_missing
            else None
        )

        report = run_pack_pipeline(
            db,
            source,
            options,
            session=session,
            pack_root=pack_root,
            translation_runner=translation_runner,
        )
        session.set_summary(report.as_dict())
        return report
    except TaskCancelled:
        add_log_unmirrored(session, "⏹️ 流水線已取消，未發布未完成的 overlay", "warning")
        session.set_summary({"status": "CANCELLED"})
        raise
    except Exception as exc:  # noqa: BLE001 - 任務邊界必須回報並終止
        logger.error("KubeJS/FTB 流水線失敗：%s\n%s", exc, traceback.format_exc())
        add_log_unmirrored(session, f"❌ 流水線失敗：{exc}", "error")
        session.set_error()
        return None
    finally:
        if db is not None:
            db.close()
        session.finish()


__all__ = [
    "discover_kubejs_ftb_pack_candidates",
    "get_pack_read_zh_cn_default",
    "run_kubejs_ftb_pipeline_service",
]
