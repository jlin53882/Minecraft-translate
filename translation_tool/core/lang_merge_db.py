"""translation_tool/core/lang_merge_db.py 模組。

用途：語系合併（階段 1／階段 2）以 Mod 資料庫為「額外的譯文來源」。

``merge_lang_dicts`` 對每個條目先到資料庫找同（模組、鍵值、原文）的既有譯文：
命中就直接放進 ``zh_tw``，優先於 jar 自帶繁中與簡中轉繁；輸出資料夾既有（含人工）
的譯文不被資料庫覆蓋。英文原文不同（mod 改過原文）或資料庫值與英文原文完全相同
（沒有產生翻譯變化）都不算資源包合併命中。資料庫未啟用、沒指定版本或從未建立時不補譯；已啟用卻
不能用（檔案不見、被占用、損壞、版本太新）時丟出例外，不產生缺少譯文的結果。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from translation_tool.core.lang_merge_provenance import source_provenance
from translation_tool.core.lm_config_rules import value_fully_translated
from translation_tool.core.lm_format_policy import lang_fragment_edges
from translation_tool.translation_db import (
    DbSettings,
    TranslationDB,
    TranslationResolver,
    load_db_settings,
    open_db_for_output,
)
from translation_tool.translation_db.content_identity import loose_text
from translation_tool.translation_db.quality import translation_issues
from translation_tool.translation_db.schema import KIND_LANG
from translation_tool.translation_db.settings import refuse_incomplete_database
from translation_tool.utils.log_unit import log_debug, log_info, log_warning


class MergeDbFill:
    """語系合併用的資料庫補譯器（可在合併的多執行緒中共用）。"""

    def __init__(self, db: TranslationDB, version: str, cross_version: bool) -> None:
        self.db = db
        self.version = version
        self.resolver = TranslationResolver(
            db,
            version,
            cross_version=cross_version,
            source_priority=db.priority,
        )
        self._lock = threading.Lock()
        self.filled = 0
        self.skipped_same_as_source = 0
        self.rejected_quality = 0
        self.rejected_quality_samples: list[str] = []

    def fill(
        self,
        mod_id: str | None,
        final_tw: dict[str, Any],
        pending: dict[str, Any],
        *,
        source_provenance_by_key: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], int]:
        """用資料庫譯文補 ``pending`` 內的條目；回傳 ``(final_tw, pending, 補上筆數)``。"""
        if not mod_id or not pending:
            return final_tw, pending, 0
        remaining: dict[str, Any] = {}
        hits = 0
        lookup = self.merge_lookup(mod_id, source_provenance_by_key)
        for key, en in pending.items():
            zh_tw = lookup(key, en)
            if zh_tw is None:
                remaining[key] = en
            else:
                final_tw[key] = zh_tw
                hits += 1
        return final_tw, remaining, hits

    def merge_lookup(
        self,
        mod_id: str | None,
        source_provenance_by_key: dict[str, dict[str, Any]] | None = None,
        raw_english: Mapping[str, Any] | None = None,
    ) -> Callable[[str, Any], str | None]:
        """回傳 ``lookup(key, en_us) -> 譯文 | None``：英文原文相同、譯文已翻完、有變化且特殊字元與原文一致才命中。

        資料庫可能保留專有名詞等「刻意維持原文」的結果，但資源包合併不能把這種
        no-op 值當成已套用的翻譯；它會回傳 ``None``，讓上層把條目留在待翻譯輸出。
        特殊字元（色碼、``%s``、``{0}`` 等）與原文不一致的譯文，以及數字或方向與原文衝突的未審核
        AI 譯文同樣不採用，也留在待翻譯輸出，與目錄翻譯讀取資料庫譯文時的把關相同。
        命中時把來源標記寫進 ``source_provenance_by_key``；沒有 ``mod_id`` 永遠不命中。
        ``raw_english`` 是舊版 ``.lang`` 保留前後空白的原文：資料庫逐字存有這個原文時
        （掃描匯入時補回的 `` to``）改用它查詢，譯文的前後空白原樣保留，不受目前設定影響。
        """

        def lookup(key: str, en: Any) -> str | None:
            if not mod_id or not isinstance(en, str):
                return None
            raw = raw_english.get(key) if raw_english is not None else None
            if isinstance(raw, str):
                # 修剪後與保留空白的寫法都拿去查：目標版本已逐字命中修剪後的原文時維持，
                # 只有保留空白的寫法逐字命中才改用（英文原文可能已經是保留空白的寫法）
                spellings = tuple(dict.fromkeys((en.strip(), en, raw)))
                if len(spellings) > 1:
                    en = self._lookup_spelling(mod_id, key, en, raw, spellings)
            hit = self.resolver.lookup(KIND_LANG, mod_id, key, en)
            if not (hit and hit.zh_tw and value_fully_translated(hit.zh_tw)):
                return None
            if loose_text(hit.zh_tw) == loose_text(en):
                with self._lock:
                    self.skipped_same_as_source += 1
                return None
            issues = translation_issues(
                en, hit.zh_tw, kind=KIND_LANG
            ) or self.resolver.untrusted_conflicts(KIND_LANG, mod_id, key, en, hit)
            if issues:
                with self._lock:
                    self.rejected_quality += 1
                    if len(self.rejected_quality_samples) < 5:
                        self.rejected_quality_samples.append(
                            f"{mod_id}:{key}（{'、'.join(issues[:2])}）"
                        )
                return None
            if source_provenance_by_key is not None:
                source_provenance_by_key[key] = {
                    **source_provenance(hit, self.db.source_catalog),
                    "value": hit.zh_tw,
                }
            with self._lock:
                self.filled += 1
            return hit.zh_tw

        return lookup

    def _lookup_spelling(
        self, mod_id: str, key: str, en: str, raw: str, spellings: tuple[str, ...]
    ) -> str:
        """舊版 ``.lang`` 條目查資料庫用的原文寫法。

        目標版本逐字存有其中一種寫法時用它（譯文原樣，含人工刻意的前後空白）。目標版本沒有、
        而目前原文是帶前後空白的片段（`` and ``）時，以實際原文查詢：其他版本存的是另一種
        前後空白（``and``）時由寬鬆命中依實際原文調整譯文的前後空白，兩邊相同時譯文原樣。
        其他情況維持依序找逐字命中的寫法。
        """
        target = self.resolver.exact_spelling(
            KIND_LANG, mod_id, key, spellings, other_versions=False
        )
        if target is not None:
            return target
        if lang_fragment_edges(raw) is not None:
            return raw
        return self.resolver.exact_spelling(KIND_LANG, mod_id, key, spellings) or en

    def close(self) -> None:
        self.db.close()


def open_merge_db_fill(
    use_db: bool | None = None,
    version: str | None = None,
    *,
    settings_snapshot: DbSettings | None = None,
) -> MergeDbFill | None:
    """依設定開啟資料庫；``use_db`` / ``version`` 為 None 時用設定檔的值（與機器翻譯一致）。"""
    settings = settings_snapshot or load_db_settings()
    enabled = settings.merge_enabled if use_db is None else bool(use_db)
    if not enabled:
        return None
    target = (version if version is not None else settings.version).strip()
    if not target:
        refuse_incomplete_database(settings)
        log_debug("語系合併：Mod 資料庫已啟用但尚未指定目標版本，略過資料庫補譯")
        return None
    expected_path = settings.resolved_path().resolve()
    db = open_db_for_output(settings, readonly=True)
    if db is None:  # 從未建立過資料庫
        return None
    if db.path.resolve() != expected_path:
        log_warning(
            "語系合併開啟的資料庫路徑與操作快照不一致，略過補譯："
            f"預期 {expected_path}，實際 {db.path.resolve()}"
        )
        db.close()
        return None
    try:
        # 整次合併讀同一份資料：期間有掃描或校對寫入，也不會混用新舊譯文
        db.hold_read_snapshot()
        versions = db.versions()
    except BaseException:
        db.close()
        raise
    if target not in versions:
        log_warning(f"語系合併目標版本 {target} 不存在於資料庫版本清單，略過資料庫補譯")
        db.close()
        return None
    log_info(f"📚 語系合併使用 Mod 資料庫補譯：{db.path.name}（目標版本 {target}）")
    return MergeDbFill(db, target, settings.cross_version)


@contextmanager
def merge_db_fill(
    use_db: bool | None = None,
    version: str | None = None,
    *,
    settings_snapshot: DbSettings | None = None,
) -> Iterator[MergeDbFill | None]:
    """``open_merge_db_fill`` 的 context manager 版本：離開時一定關閉資料庫並記錄統計。"""
    fill = open_merge_db_fill(use_db, version, settings_snapshot=settings_snapshot)
    try:
        yield fill
    finally:
        if fill is not None:
            stats = fill.resolver.stats
            log_info(
                f"📚 語系合併由資料庫補上 {fill.filled} 筆譯文"
                f"（目標版本 {stats.hit_target}　跨版本沿用 {stats.hit_cross}"
                f"　原文相同略過 {fill.skipped_same_as_source}"
                f"　特殊字元不一致或數字、方向衝突略過 {fill.rejected_quality}）"
            )
            if fill.rejected_quality:
                log_warning(
                    f"⚠️ 資料庫有 {fill.rejected_quality} 筆譯文特殊字元與原文不一致，"
                    "或是未審核的 AI 譯文數字、方向與原文衝突，"
                    "未套用到合併輸出，條目留在待翻譯："
                    + "；".join(fill.rejected_quality_samples)
                )
            fill.close()
