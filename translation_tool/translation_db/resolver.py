"""resolver.py

翻譯流程使用的資料庫查詢與寫回。

查詢順序（由呼叫端決定整體流程：**資料庫 → 快取 → AI**）：

1. 目標版本自己的譯文（原文必須與資料庫的 en_us 完全一致）；
2. 其他版本中原文相同的譯文（可由設定關閉），取版本最接近者。

同一個條目有多個來源時，已用 ``effective`` 依來源優先序選出最佳譯文。
"""

from __future__ import annotations

import itertools
import re
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from translation_tool.core.meaning_conflicts import meaning_conflicts
from translation_tool.translation_db.content_identity import same_original
from translation_tool.translation_db.identity import (
    classify_file,
    classify_sniffed_book_file,
)
from translation_tool.translation_db.models import WriteBackItem, WriteBackStats
from translation_tool.translation_db.repository import TranslationDB
from translation_tool.translation_db.schema import AI_SOURCES

_VER = re.compile(r"\d+(?:\.\d+)+")

# 已載入模組表的記憶體上限（以資料列計）。合併與翻譯都是一個模組處理完才換下一個，
# 因此只要保留最近用過的模組就不必重新查詢；2000 個模組的整包不會把所有模組表留在記憶體。
DEFAULT_MAX_CACHED_ROWS = 150_000
# 不論列數多少至少保留的最近模組數（涵蓋同時處理不同模組的工作執行緒）。
MIN_CACHED_MODS = 8


def version_number(label: str) -> int:
    """把版本標籤（取最後一個 ``1.21.1`` 形式的數字）轉成可比較的整數；找不到回傳 0。"""
    found = _VER.findall(label or "")
    if not found:
        return 0
    parts = [int(p) for p in found[-1].split(".")][:3]
    parts += [0] * (3 - len(parts))
    return parts[0] * 1_000_000 + parts[1] * 1_000 + parts[2]


@dataclass(frozen=True)
class Hit:
    zh_tw: str
    source: int
    mc_version: str
    cross: bool  # 來自其他版本
    original: str  # 資料庫裡這筆譯文自己的原文（寬鬆命中時與查詢的原文不同）


@dataclass
class ResolverStats:
    hit_target: int = 0
    hit_cross: int = 0
    # 命中的原文只差大小寫或同一行內空白（只在實際回傳命中時計，也已計入 hit_target／hit_cross）
    hit_loose: int = 0
    en_mismatch: int = 0  # 資料庫有同鍵值，但原文不同
    miss: int = 0
    # 命中的是未審核 AI 譯文，且數字或方向與原文衝突（仍計入 hit_target／hit_cross）
    meaning_conflict: int = 0


class TranslationResolver:
    """以 ``(類型, 模組, 鍵值, 原文)`` 查詢目標版本的既有譯文。

    原文先逐字比對；沒有逐字相同的才退回寬鬆比對（``same_original``）（不分大小寫、同一行內連續空白視為一個），
    與掃描判斷「原文已變動」的規則一致。
    """

    def __init__(
        self,
        db: TranslationDB,
        version: str,
        *,
        cross_version: bool = True,
        source_priority: tuple[int, ...] | None = None,
        max_cached_rows: int = DEFAULT_MAX_CACHED_ROWS,
    ) -> None:
        self.db = db
        self.version = version
        self.cross_version = cross_version
        self.source_priority = source_priority
        self.stats = ResolverStats()
        self._lock = threading.Lock()
        self._stats_lock = threading.Lock()  # 統計與載入模組表分開鎖，避免互相等待
        self._mods: dict[
            str, dict[tuple[str, str], list[tuple[str, str, str, int]]]
        ] = {}
        self._target = version_number(version)
        self._max_rows = max(0, int(max_cached_rows))
        self._rows: dict[str, int] = {}  # 模組 → 該表的資料列數
        self._used: dict[str, int] = {}  # 模組 → 最近使用序號（越大越新）
        self._clock = itertools.count(1)
        self.loads = 0  # 實際向資料庫載入模組表的次數

    def _mod_table(self, mod_id: str):
        # 已載入的模組不用拿鎖：其他執行緒正在載入另一個模組時（一次查詢要數十毫秒），
        # 查詢已載入模組的執行緒不該被擋住。字典只會新增完整的表，不會原地修改；
        # 最近使用序號只是淘汰排序的提示，競爭時寫入較舊的序號也無妨。
        table = self._mods.get(mod_id)
        if table is not None:
            self._used[mod_id] = next(self._clock)
            return table
        with self._lock:
            table = self._mods.get(mod_id)
            if table is None:
                table = self._load_table(mod_id)
                self._mods[mod_id] = table
                self._used[mod_id] = next(self._clock)
                self._evict_locked(keep=mod_id)
            return table

    def _load_table(self, mod_id: str):
        table: dict[tuple[str, str], list[tuple[str, str, str, int]]] = {}
        if self.source_priority is None:
            rows = self.db.load_mod(mod_id)
        else:
            rows = self.db.load_mod_for_priority(mod_id, self.source_priority)
        count = 0
        for kind, key, en, ver, tw, src in rows:
            table.setdefault((sys.intern(kind), key), []).append(
                (en, sys.intern(ver), tw, src)
            )
            count += 1
        self._rows[mod_id] = count
        self.loads += 1
        return table

    def _evict_locked(self, *, keep: str) -> None:
        """超過列數上限時淘汰最久沒用的模組表（至少保留最近 ``MIN_CACHED_MODS`` 個與剛載入的）。"""
        total = sum(self._rows.values())
        if total <= self._max_rows or len(self._mods) <= MIN_CACHED_MODS:
            return
        for victim in sorted(self._used, key=self._used.__getitem__):
            if total <= self._max_rows or len(self._mods) <= MIN_CACHED_MODS:
                break
            if victim == keep:
                continue
            total -= self._rows.pop(victim, 0)
            self._mods.pop(victim, None)
            self._used.pop(victim, None)

    def _bump(self, field: str) -> None:
        """多執行緒共用時，統計計數必須在鎖內遞增（``+=`` 不是原子操作）。"""
        with self._stats_lock:
            setattr(self.stats, field, getattr(self.stats, field) + 1)

    def exact_spelling(
        self,
        kind: str,
        mod_id: str,
        key: str,
        spellings: tuple[str, ...],
        *,
        other_versions: bool = True,
    ) -> str | None:
        """``spellings`` 中依查詢順序最先逐字命中的寫法；都沒有逐字命中時回傳 None。

        與 ``lookup`` 同一個順序：目標版本優先（依 ``spellings`` 順序），其次才是其他版本
        （關閉跨版本沿用或 ``other_versions=False`` 時不看）。其他版本的寫法不能取代目標版本
        已逐字命中的寫法。
        """
        cands = self._mod_table(mod_id).get((kind, key)) or ()
        for spelling in spellings:
            if spelling and any(
                c[0] == spelling and c[1] == self.version for c in cands
            ):
                return spelling
        if not (self.cross_version and other_versions):
            return None
        for spelling in spellings:
            if spelling and any(c[0] == spelling for c in cands):
                return spelling
        return None

    def lookup(self, kind: str, mod_id: str, key: str, en_us: str) -> Hit | None:
        """依目標版本優先查譯文：目標逐字 → 目標寬鬆 → 其他版本逐字 → 其他版本寬鬆。

        寬鬆＝``same_original``（不分大小寫、同一行內連續空白視為一個，且沒有該類型品質檢查的硬結構差異），與掃描判斷「原文已變動」
        同一套規則；換行位置與 ``%s``／``%S`` 這類格式碼的大小寫仍視為不同原文。寬鬆命中的
        譯文前後空白改成與查詢的原文一致（譯文是別種寫法的原文翻的，前後空白不一定相同）。
        """
        if not en_us:
            return None
        cands = self._mod_table(mod_id).get((kind, key))
        if not cands:
            self._bump("miss")
            return None
        exact = [c for c in cands if c[0] == en_us]
        own = next((c for c in exact if c[1] == self.version), None)
        if own is not None:
            self._bump("hit_target")
            return Hit(own[2], own[3], own[1], False, own[0])
        loose = [c for c in cands if c[0] != en_us and same_original(kind, c[0], en_us)]
        own = next((c for c in loose if c[1] == self.version), None)
        if own is not None:
            self._bump("hit_target")
            self._bump("hit_loose")
            return Hit(
                _match_edges(en_us, own[0], own[2]), own[3], own[1], False, own[0]
            )
        others = exact or loose
        if not others:
            self._bump("en_mismatch")
            return None
        if not self.cross_version:
            self._bump("miss")
            return None
        best = min(others, key=lambda c: abs(version_number(c[1]) - self._target))
        self._bump("hit_cross")
        if others is exact:
            return Hit(best[2], best[3], best[1], True, best[0])
        self._bump("hit_loose")
        return Hit(
            _match_edges(en_us, best[0], best[2]), best[3], best[1], True, best[0]
        )

    def untrusted_conflicts(
        self, kind: str, mod_id: str, key: str, en_us: str, hit: Hit
    ) -> list[str]:
        """未審核的 AI 譯文與原文的數字或方向衝突；有內容時呼叫端不應沿用這筆譯文。

        人工、模組自帶、匯入與已審核的譯文一律可信，不檢查；同模組有相同原文、相同譯文的已審核
        條目時也可信。多數譯文沒有衝突，只有真的衝突時才另外查審核狀態。
        """
        if hit.source not in AI_SOURCES:
            return []
        issues = meaning_conflicts(en_us, hit.zh_tw)
        if not issues or self.db.ai_translation_reviewed(
            kind,
            mod_id,
            key,
            hit.mc_version,
            hit.original,
            hit.source,
            zh_tw=hit.zh_tw,
        ):
            return []
        if self.db.has_reviewed_twin(mod_id, hit.original, hit.zh_tw):
            return []
        self._bump("meaning_conflict")
        return issues


def _edges(text: str) -> tuple[str, str]:
    return text[: len(text) - len(text.lstrip())], text[len(text.rstrip()) :]


def _match_edges(en_us: str, stored_en: str, zh_tw: str) -> str:
    """寬鬆命中的譯文：前後空白與查詢的原文不一致時才改成與查詢的原文相同。

    資料庫那份原文與查詢的原文前後空白相同時，譯文原樣使用（原文與譯文刻意不同的空白，
    例如 ``Speed: `` 譯成 ``速度：``，不動）；譯文內部的空白不動。
    """
    wanted = _edges(en_us)
    if _edges(stored_en) == wanted:
        return zh_tw
    return f"{wanted[0]}{zh_tw.strip()}{wanted[1]}"


def item_identity(item: dict[str, Any], root: str | Path):
    """翻譯項目（``file`` / ``path`` / ``source_text``）→ ``(類型, 模組, 鍵值, 原文)``；不適用回傳 None。"""
    hinted = item.get("db_ident")  # 掃描時已知身分（依內容辨識的指南）
    if hinted is not None:
        en = item.get("source_text") or ""
        return (*hinted, en) if en else None
    ident = classify_file(item.get("file") or "", root)
    if ident is None and item.get("cache_type") == "patchouli":
        # 路徑上沒有書籍資料夾／語系資料夾、由內容辨識的手冊（IE manual、herbsandharvest books）：
        # 套用與掃描端相同的鍵值規則，否則寫入資料庫的譯文翻譯時永遠查不到。
        ident = classify_sniffed_book_file(item.get("file") or "", root)
    if ident is None or ident.lang != "en_us":
        return None
    en = item.get("source_text") or item.get("text") or ""
    path = str(item.get("path") or "")
    if not en or not path:
        return None
    return ident.kind, ident.mod_id, ident.item_key(path), en


def split_items_by_db(
    resolver: TranslationResolver | None,
    items: list[dict[str, Any]],
    root: str | Path,
    *,
    is_translated=None,
    is_valid_hit=None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """拆分資料庫命中；命中也必須通過呼叫端提供的品質准入，未審核的 AI 譯文不可與原文衝突。"""
    if resolver is None:
        return [], items
    hits: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for item in items:
        ident = item_identity(item, root)
        hit = resolver.lookup(*ident) if ident else None
        if (
            hit
            and hit.zh_tw
            and (is_translated is None or is_translated(hit.zh_tw))
            and not resolver.untrusted_conflicts(*ident, hit)
        ):
            new_item = dict(item)
            new_item["text"] = hit.zh_tw
            if is_valid_hit is None or is_valid_hit(new_item, hit.zh_tw):
                hits.append(new_item)
            else:
                rest.append(item)
        else:
            rest.append(item)
    return hits, rest


@dataclass
class WriteBackBuffer:
    """收集翻譯結果並寫回資料庫（快取命中與 AI 翻譯皆可加入；只新增、不覆蓋）。"""

    db: TranslationDB
    version: str
    root: str | Path
    fill_other_versions: bool = True
    stats: WriteBackStats = field(default_factory=WriteBackStats)
    _pending: list[WriteBackItem] = field(default_factory=list)

    def add(self, item: dict[str, Any], translated: str | None = None) -> None:
        ident = item_identity(item, self.root)
        text = (translated if translated is not None else item.get("text")) or ""
        if ident is None or not str(text).strip():  # 只用 strip 判斷空白，內容原樣寫入
            return
        kind, mod_id, key, en = ident
        self._pending.append(WriteBackItem(kind, mod_id, key, en, str(text)))

    def add_many(self, items: Iterable[dict[str, Any]]) -> None:
        for item in items:
            self.add(item)

    @property
    def pending_count(self) -> int:
        """還沒寫進資料庫的項目數。"""
        return len(self._pending)

    def flush(self) -> WriteBackStats:
        """把累積的項目寫入資料庫；回傳本次統計（並累計到 ``self.stats``）。

        寫入失敗時項目留在清單裡，下次再寫。
        """
        if not self._pending:
            return WriteBackStats()
        batch = list(self._pending)
        done = self.db.write_back(
            self.version, batch, fill_other_versions=self.fill_other_versions
        )
        del self._pending[: len(batch)]
        self.stats.written += done.written
        self.stats.filled_other += done.filled_other
        self.stats.variant_written += done.variant_written
        self.stats.skipped += done.skipped
        return done
