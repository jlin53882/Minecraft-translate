"""Mod 翻譯資料庫的服務層（供 UI 使用）：開啟資料庫、版本清單、掃描任務、儀表板摘要。

UI 不直接碰 SQL；資料庫存取都經過 ``translation_tool.translation_db``。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.services_impl.logging_service import UI_LOG_HANDLER
from app.services_impl.moddb_species_service import (
    STATUS_ERROR,
    STATUS_FOUND,
    STATUS_NOT_FOUND,
    STATUS_RATE_LIMITED,
    SpeciesCandidate,
    SpeciesLookup,
    SpeciesScanResult,
    cached_species_lookup,
    is_potential_species_name,
    is_species_candidate,
    lookup_species,
    lookup_species_name,
    scan_species_candidates,
    species_kind_options,
    species_pack_options,
    species_scope_options,
)
from app.services_impl.pipelines._pipeline_logging import (
    ensure_pipeline_logging,
    mirror_session_log,
)
from app.tasks.task_session import add_log_unmirrored
from translation_tool.core.format_tokens import format_tokens, token_category
from translation_tool.core.pack_version_detect import (
    read_pack_identity,
    same_minecraft_release,
)
from translation_tool.translation_db import (
    SOURCE_NAMES,
    BatchReplaceChange,
    BatchReplacePlan,
    BatchReplaceResult,
    BulkReviewCandidate,
    BulkReviewPlan,
    BulkReviewResult,
    DbSettings,
    EntryDetail,
    EntryFilter,
    EntryRow,
    QualityFilter,
    ReviewPreviewItem,
    SmartReviewCandidate,
    SmartReviewRunResult,
    SmartReviewSnapshot,
    TimeFilter,
    TranslationDB,
    VersionStat,
    load_db_settings,
    missing_database_problem,
    open_db,
    open_db_for_output,
)
from translation_tool.translation_db.content_identity import (
    content_mod_value,
    pack_label,
    pack_scope_of,
)
from translation_tool.translation_db.cross_version_review import (
    REFERENCE_LATEST,
    ApplyItem,
    CrossVersionRow,
    VersionRef,
    reference_issues,
    target_issues,
)
from translation_tool.translation_db.db_status import quick_write_problem
from translation_tool.translation_db.models import QUALITY_TOKEN_CATEGORIES
from translation_tool.translation_db.quality import token_issues, whitespace_note
from translation_tool.translation_db.query_interrupt import (
    QueryCancelled,
    QueryInterrupt,
)
from translation_tool.translation_db.same_text_review import (
    CATEGORY_FILL,
    CATEGORY_INCONSISTENT,
    MAX_SOURCE_CHARS,
    CanonicalCandidate,
    SameTextApplyItem,
    SameTextApplyResult,
    SameTextGroup,
    SameTextMember,
    mods_with_groups,
)
from translation_tool.translation_db.scanner import ScanOptions, scan_folder_generator
from translation_tool.translation_db.schema import (
    SRC_AI,
    SRC_CUSTOM,
    SRC_I18N,
    SRC_JAR_CN,
    SRC_JAR_TW,
    SRC_MANUAL,
    SRC_SUBTITLE,
)
from translation_tool.translation_db.settings import database_problem as _db_problem
from translation_tool.translation_db.settings import (
    describe_db_path,
    normalize_db_path,
    preview_new_source_names,
    strip_quotes,
)
from translation_tool.translation_db.time_filters import (
    custom_date_bounds,
    format_taipei_time,
    quick_date_bounds,
)
from translation_tool.utils.cancellation import cancel_scope
from translation_tool.utils.config_manager import load_config
from translation_tool.utils.log_unit import log_exception
from translation_tool.utils.worker_count import resolve_worker_count

# View 經由本模組取用資料庫型別與常數（View 不直接 import translation_tool 引擎）
__all__ = [
    "CATEGORY_FILL",
    "CATEGORY_INCONSISTENT",
    "MAX_SOURCE_CHARS",
    "NO_PACK_SCOPE_HINT",
    "PACK_SCOPE_HINT",
    "QUALITY_TOKEN_CATEGORIES",
    "REFERENCE_LATEST",
    "SOURCE_NAMES",
    "SRC_AI",
    "SRC_CUSTOM",
    "SRC_I18N",
    "SRC_JAR_CN",
    "SRC_JAR_TW",
    "SRC_MANUAL",
    "SRC_SUBTITLE",
    "STATUS_ERROR",
    "STATUS_FOUND",
    "STATUS_NOT_FOUND",
    "STATUS_RATE_LIMITED",
    "ApplyItem",
    "BatchReplaceChange",
    "BatchReplacePlan",
    "BatchReplaceResult",
    "BulkReviewCandidate",
    "BulkReviewPlan",
    "BulkReviewResult",
    "CanonicalCandidate",
    "CrossVersionRow",
    "DbSettings",
    "EntryDetail",
    "EntryFilter",
    "EntryRow",
    "QualityFilter",
    "QueryCancelled",
    "ReviewPreviewItem",
    "SameTextApplyItem",
    "SameTextApplyResult",
    "SameTextGroup",
    "SameTextMember",
    "ScanOptions",
    "SmartReviewCandidate",
    "SmartReviewRunResult",
    "SmartReviewSnapshot",
    "SpeciesCandidate",
    "SpeciesLookup",
    "SpeciesScanResult",
    "TimeFilter",
    "TranslationDB",
    "VersionRef",
    "VersionStat",
    "cached_species_lookup",
    "content_mod_value",
    "current_settings",
    "custom_date_bounds",
    "custom_source_codes",
    "database_problem",
    "database_version_choices",
    "describe_db_path",
    "format_taipei_time",
    "format_tokens",
    "is_potential_species_name",
    "is_species_candidate",
    "load_db_settings",
    "lookup_species",
    "lookup_species_name",
    "missing_database_problem",
    "mods_in_pack",
    "mods_with_groups",
    "normalize_db_path",
    "open_database",
    "open_database_for_output",
    "pack_format_hint",
    "pack_label",
    "pack_scope_options",
    "pack_scopes_of",
    "preview_new_source_names",
    "quick_date_bounds",
    "reference_issues",
    "run_moddb_scan_service",
    "scan_species_candidates",
    "species_kind_options",
    "species_pack_options",
    "species_scope_options",
    "strip_quotes",
    "summarize_database",
    "target_issues",
    "token_category",
    "token_issues",
    "version_choices",
    "warm_stats_quietly",
    "whitespace_note",
]

logger = logging.getLogger(__name__)

VERSION_FILE = (
    Path(__file__).resolve().parents[2]
    / "translation_tool"
    / "core"
    / "resource_pack_version.json"
)


def custom_source_codes() -> list[int]:
    """使用者自訂來源（在設定「來源優先順序」輸入的新名稱）的代碼，依代碼排序。"""
    return list(current_settings().source_catalog.custom_codes)


def current_settings() -> DbSettings:
    """目前設定（每次讀取，存檔後不必重開頁面）。"""
    return load_db_settings()


def database_problem(settings: DbSettings | None = None) -> str:
    """設定的資料庫存在但不能用的原因（讓畫面不要誤顯示成「尚未建立」）；正常回傳空字串。"""
    return _db_problem(settings or current_settings())


def open_database(
    *,
    create: bool = True,
    settings: DbSettings | None = None,
    readonly: bool = False,
) -> TranslationDB | None:
    """依指定或目前設定開啟資料庫；唯讀查詢不建立、遷移或同步來源優先序。"""
    return open_db(settings or current_settings(), create=create, readonly=readonly)


def open_database_for_output(
    *, create: bool = False, readonly: bool = False
) -> TranslationDB | None:
    """會產生成品的流程依目前設定開啟資料庫；不能用時丟出說明原因的例外。"""
    return open_db_for_output(current_settings(), create=create, readonly=readonly)


@contextmanager
def moddb_read_snapshot(
    settings: DbSettings | None = None,
    *,
    interrupt: QueryInterrupt | None = None,
) -> Iterator[TranslationDB | None]:
    """開啟 worker 專用的唯讀連線，並在一個讀取交易內提供一致的快照。

    資料庫不存在時 yield ``None``。離開時一律 rollback 並關閉連線；交易歸這個
    context manager 所有，呼叫端不碰 ``_conn``。``interrupt`` 讓其他執行緒可以中斷
    這條連線上的查詢；查詢被中斷時 ``sqlite3.OperationalError`` 會轉成 ``QueryCancelled``。
    """
    db = open_database(create=False, settings=settings, readonly=True)
    try:
        if db is not None:
            if interrupt is not None:
                interrupt.raise_if_cancelled()
                interrupt.attach(db._conn)
            db._conn.execute("BEGIN")
        try:
            yield db
        except sqlite3.OperationalError as exc:
            if interrupt is not None and interrupt.cancelled:
                raise QueryCancelled from exc
            raise
    finally:
        if interrupt is not None:
            interrupt.detach()
        if db is not None:
            try:
                if db._conn.in_transaction:
                    db._conn.rollback()
            finally:
                db.close()


def database_data_generation(db: TranslationDB | None) -> str | None:
    """回傳可偵測內外部寫入的快取世代，供 UI 判斷快照是否過期。"""
    return db._cache_generation() if db is not None else None


def _query_readonly[T](
    settings: DbSettings, read: Callable[[TranslationDB], T]
) -> T | None:
    """以唯讀連線查詢；資料庫不存在或不能用時回傳 ``None``。

    頁面建構時在介面執行緒呼叫。可寫開啟會完整核對保護清單，十幾萬筆需要一秒左右，不適合查詢。
    尚未升級的舊資料庫可能缺少查詢需要的結構，這時才改以可寫方式開啟（會升級）。
    """
    db = open_db(settings, create=False, readonly=True)
    if db is None:
        return None
    try:
        return read(db)
    except sqlite3.Error as exc:
        logger.debug("唯讀查詢失敗，改以可寫方式開啟：%s", exc)
    finally:
        db.close()
    db = open_db(settings, create=False)
    if db is None:
        return None
    try:
        return read(db)
    finally:
        db.close()


def database_version_choices(settings: DbSettings | None = None) -> list[str]:
    """讀取指定資料庫中已存在的版本，不建立資料庫。"""
    versions = _query_readonly(
        settings or current_settings(), lambda db: list(db.versions())
    )
    return versions or []


def version_choices(db: TranslationDB | None = None) -> list[str]:
    """遊戲版本候選：資料庫已有的版本在前，其後是資源包版本清單（與打包頁同一份）。"""
    seen: list[str] = []
    if db is not None:
        seen.extend(db.versions())
    try:
        labels = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        # 新版本在檔案後方，倒序讓常用的新版在前
        for label in reversed(list(labels)):
            if label not in seen:
                seen.append(label)
    except (OSError, ValueError) as exc:
        logger.debug("讀取版本清單失敗：%s", exc)
    return seen


PACK_SCOPE_HINT = (
    "匯入 KubeJS／FTB Quests 時所選資料夾（或 ZIP）的名稱；不一定是模組包，自建內容也會列在這裡。"
    "模組 jar 的內容不分模組包版本。"
)
NO_PACK_SCOPE_HINT = "這個遊戲版本沒有匯入 KubeJS／FTB Quests 內容"


def pack_scope_options(scopes: Sequence[str]) -> list[tuple[str, str]]:
    """模組包版本選單的 ``(值, 顯示文字)``：值是模組包身分，文字是資料夾名稱。

    不同位置的同名資料夾在名稱後面加上路徑雜湊的前六碼，否則選單上分不出來。
    """
    names = [scope.rpartition("@")[0] for scope in scopes]
    options: list[tuple[str, str]] = []
    for scope, name in zip(scopes, names, strict=True):
        duplicated = names.count(name) > 1
        suffix = f"（{scope.rpartition('@')[2][:6]}）" if duplicated else ""
        options.append((scope, f"{name}{suffix}"))
    return options


def pack_scopes_of(mods: Sequence[str]) -> list[str]:
    """模組清單中出現的模組包身分（排序、不重複）。"""
    return sorted({scope for mod_id in mods if (scope := pack_scope_of(mod_id))})


def mods_in_pack(mods: Sequence[str], scope: str | None) -> list[str]:
    """模組清單中屬於指定模組包身分的模組；``scope`` 為空時回傳整份清單。"""
    if not scope:
        return list(mods)
    return [mod_id for mod_id in mods if pack_scope_of(mod_id) == scope]


def pack_format_hint(label: str) -> str:
    """版本標籤對應的 pack_format 說明（沒有對應時回傳空字串）。"""
    try:
        data = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        info = data.get(label)
        if info:
            lo, hi = info.get("min_format"), info.get("max_format")
            return f"pack_format {lo}" if lo == hi else f"pack_format {lo}–{hi}"
    except (OSError, ValueError) as exc:
        logger.warning("讀取版本對照檔失敗（%s）：%s", VERSION_FILE, exc)
    return ""


def summarize_database(settings: DbSettings | None = None) -> dict[str, Any] | None:
    """儀表板用的簡要摘要；資料庫不存在時回傳 None（不會建立檔案）。

    檔案存在卻不能用（其他用途的 SQLite、版本太新）時回傳 ``{"problem": 原因}``，
    讓畫面說明原因而不是誤顯示「尚未建立」。
    """
    settings = settings or current_settings()

    def read(db: TranslationDB) -> tuple[str, list[VersionStat]]:
        return quick_write_problem(db._conn, db.path), db.version_stats()

    result = _query_readonly(settings, read)
    if result is None:
        problem = _db_problem(settings)
        if not problem and settings.resolved_path().is_file():
            problem = f"資料庫目前無法開啟：{settings.resolved_path()}"
        return {"problem": problem} if problem else None
    problem, stats = result
    if problem:  # 讀得到但不能寫入：任務開始前就要說明
        return {"problem": problem}
    total = sum(s.total for s in stats)
    translated = total - sum(s.untranslated for s in stats)
    return {
        "versions": [s.mc_version for s in stats],
        "entries": total,
        "translated": translated,
        "progress": round(100 * translated / total) if total else 0,
        "target_version": settings.version,
    }


def _log_both(session, text: str, level: str = "info") -> None:
    """掃描進度同時寫入 UI（session）與後台 log（加 ``[Mod 資料庫掃描]`` 前綴）。"""
    mirror_session_log(session, logger, text, level, prefix="[Mod 資料庫掃描] ")


def warm_stats_quietly(db: TranslationDB) -> None:
    """寫入後預先算好總覽統計（在背景任務執行緒做，之後切到總覽頁就不必等）。"""
    try:
        db.warm_stats()
    except Exception as exc:  # noqa: BLE001 - 統計預熱失敗不影響任務結果
        logger.debug("統計預熱略過：%s", exc)


def _reject_unknown_translation_source(session, source: int) -> None:
    _log_both(
        session,
        f"[錯誤] 譯文來源代碼 {source} 不在目前資料庫的來源清單中，"
        "請重新選擇「譯文來源標記」。",
        "error",
    )
    session.set_error()


def _report_format_mismatch(session, db, options, report) -> None:
    """匯入完成後，統計本次匯入的條目中譯文與原文特殊字元不一致的筆數並提示。

    只提示、不改變匯入結果：模組自帶或簡轉繁的譯文照常寫入 DB。各輸出流程的處理不同
    （語系合併保留並警告、Markdown 與 KubeJS／FTB 輸出會擋下或回報），
    也能用條目校對的「token 不一致」篩選找出來。
    """
    if options.dry_run or not report.touched_entry_ids:
        return
    try:
        report.format_mismatch = db.count_format_mismatch(report.touched_entry_ids)
    except Exception:  # noqa: BLE001 - 統計只是提示，失敗不能讓已提交的匯入變成失敗
        log_exception("統計匯入條目的格式不一致筆數失敗")
        return
    if report.format_mismatch:
        _log_both(
            session,
            f"⚠️ 本次匯入的條目中有 {report.format_mismatch:,} 筆譯文的特殊字元"
            "（色碼、%s、{0} 等）與原文不一致；仍已匯入，輸出時部分流程會擋下或回報，"
            "可在條目校對用「token 不一致」篩選檢視。",
            "warning",
        )
        session.set_summary(report.as_dict())


def _reuse_reviewed_after_scan(session, db, options, report) -> None:
    """匯入完成後，沿用其他版本已審核的相同譯文；衝突與目標已審核者只回報。

    範圍是本次匯入交易實際新增的條目與新增譯文的條目（``report.touched_entry_ids``）。
    """
    if options.dry_run or not options.reuse_reviewed:
        return
    try:
        result = db.reuse_reviewed_translations(
            options.version, entry_ids=report.touched_entry_ids
        )
    except Exception:  # noqa: BLE001 - 沿用是匯入後的選用步驟，失敗不能讓已提交的匯入變成失敗
        log_exception("匯入後沿用其他版本已審核譯文失敗")
        _log_both(
            session,
            "[警告] 匯入已完成，但沿用其他版本已審核譯文失敗，可稍後到「版本差異審核」手動處理；"
            "詳情見後台 log",
            "warning",
        )
        return
    report.reuse_applied = result.applied
    report.reuse_conflicts = result.conflicts
    report.reuse_skipped_reviewed = result.skipped_reviewed
    report.reuse_source_changed = result.source_changed
    report.reuse_quality_blocked = result.quality_blocked
    report.reuse_jar_english = result.jar_english
    report.reuse_history_id = result.history_id
    session.set_summary(report.as_dict())
    if (
        result.applied
        or result.conflicts
        or result.skipped_reviewed
        or result.source_changed
        or result.quality_blocked
    ):
        _log_both(
            session,
            f"♻️ 沿用其他版本已審核譯文：沿用 {result.applied:,} 筆"
            + (
                f"（其中原文不同但 jar 英文相同 {result.jar_english:,} 筆）"
                if result.jar_english
                else ""
            )
            + "、"
            f"衝突未處理 {result.conflicts:,} 筆、目標已審核保留 "
            f"{result.skipped_reviewed:,} 筆、原文不同待判斷 {result.source_changed:,} 筆、"
            f"特殊字元與原文不一致未沿用 {result.quality_blocked:,} 筆"
            "（可到「版本差異審核」檢視、逐筆確認與復原）",
        )


def _consume_scan(session, db, folder, options, cancelled, workers: int) -> None:
    """執行掃描並把進度與摘要寫進 session；完成後依選項沿用其他版本已審核譯文。"""
    report = None
    with cancel_scope(cancelled):
        for update in scan_folder_generator(
            db, folder, options, should_cancel=cancelled, workers=workers
        ):
            if update.get("log"):
                _log_both(session, update["log"], update.get("level", "info"))
            if update.get("progress") is not None:
                session.set_progress(update["progress"])
            if update.get("report") is not None:
                report = update["report"]
                session.set_summary(report.as_dict())
    if db is not None and report is not None and not cancelled():
        _report_format_mismatch(session, db, options, report)
        _reuse_reviewed_after_scan(session, db, options, report)


def _check_pack_version(
    session, folder: str, options: ScanOptions, *, confirmed_pack_version: str
) -> bool:
    """把模組包身分寫進日誌；版本與選擇不同系列且未確認時回傳 False，不可寫入。"""
    if options.translated:
        return True  # 翻譯 ZIP 沒有模組包描述檔
    identity = read_pack_identity(folder)
    if identity is None:
        _log_both(session, "來源沒有可讀的模組包版本，請自行確認選擇的遊戲版本")
        return True
    shown = f"{identity.name or '（未命名）'}，Minecraft {identity.version}" + (
        f"，{identity.loader}" if identity.loader else ""
    )
    _log_both(session, f"來源模組包：{shown}（{identity.descriptor}）")
    if same_minecraft_release(options.version, identity.version):
        return True
    message = f"遊戲版本不符：選擇 {options.version}，模組包是 {identity.version}"
    if options.dry_run or confirmed_pack_version == identity.version:
        _log_both(session, message, "warning")
        return True
    _log_both(session, f"{message}；未寫入資料庫", "error")
    session.set_summary(
        {
            "version_conflict": {
                "selected": options.version,
                "detected": identity.version,
                "pack": identity.name,
            }
        }
    )
    session.set_error()  # 沒有掃描：任務紀錄不可顯示為已完成
    return False


def run_moddb_scan_service(
    folder: str,
    options: ScanOptions,
    session,
    *,
    manage_session: bool = True,
    confirmed_pack_version: str = "",
) -> None:
    """掃描 mods 資料夾並寫入資料庫（背景執行；進度與日誌寫入 ``session``）。

    模組包描述檔的遊戲版本與 ``options.version`` 不同系列時不寫入，摘要帶
    ``version_conflict``；使用者確認後以 ``confirmed_pack_version``（提示過的版本）重跑，版本又變時再擋。
    """
    ensure_pipeline_logging()
    db: TranslationDB | None = None

    def cancelled() -> bool:
        return bool(getattr(session, "cancel_requested", False))

    try:
        if manage_session:
            session.start()
        UI_LOG_HANDLER.set_session(session)
        if not _check_pack_version(
            session, folder, options, confirmed_pack_version=confirmed_pack_version
        ):
            return
        db = open_database(create=not options.dry_run)
        if db is None and (not options.dry_run or database_problem()):
            settings = current_settings()
            _log_both(
                session,
                "[錯誤] 無法開啟 Mod 資料庫："
                + (
                    database_problem()
                    or f"請檢查設定中的資料庫路徑與檔案權限（{settings.resolved_path()}）"
                ),
                "error",
            )
            session.set_error()
            return
        if (
            options.translated
            and options.translation_source
            not in current_settings().source_catalog.codes
        ):
            _reject_unknown_translation_source(session, options.translation_source)
            return
        _log_both(
            session,
            f"開始{'預覽' if options.dry_run else '掃描'}：版本 {options.version}，來源 {folder}"
            + (f"，資料庫 {db.path}" if db is not None else "（預覽模式，不寫入）"),
        )
        workers = resolve_worker_count("moddb_scan", load_config())
        _consume_scan(session, db, folder, options, cancelled, workers)
    except Exception as exc:  # noqa: BLE001 - 背景任務：任何失敗都要回報到 session，不可讓執行緒默默結束
        logger.error(
            "Mod 資料庫掃描失敗（版本 %s，來源 %s）: %s\n%s",
            options.version,
            folder,
            exc,
            traceback.format_exc(),
            extra={"ui_mirrored": True},
        )
        # 完整堆疊已寫入後台（上面的 logger.error）；畫面只顯示摘要，不重複鏡像
        add_log_unmirrored(
            session,
            f"[致命錯誤] 掃描失敗：{exc}（詳細堆疊請看後台 log）",
            "error",
        )
        session.set_error()
    finally:
        if db is not None:
            if not options.dry_run:
                warm_stats_quietly(db)
            db.close()
        UI_LOG_HANDLER.set_session(None)
        if manage_session:
            session.finish()
