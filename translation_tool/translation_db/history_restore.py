"""把一個來源回到某次操作之前或之後的內容：先預覽，確認時在寫入交易內重新核對。

只改這一個來源的譯文、校驗者與審核狀態；其他來源、其他版本與其他原文都不動。回復本身新增一筆歷史，
原來的紀錄不會改變。能不能回復由 ``history_evidence`` 判斷，紀錄不完整就只能查看。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from translation_tool.translation_db.entry_identity import check_identity
from translation_tool.translation_db.entry_protection import contains as is_listed
from translation_tool.translation_db.entry_protection import (
    is_enabled as protection_enabled,
)
from translation_tool.translation_db.entry_protection import marker as protection_marker
from translation_tool.translation_db.history_archive import STATE_ENABLED
from translation_tool.translation_db.history_archive import (
    fingerprint as archive_fingerprint,
)
from translation_tool.translation_db.history_archive import status as archive_status
from translation_tool.translation_db.history_evidence import ABSENT, SourceState
from translation_tool.translation_db.history_retention import HISTORY_RETENTION_LIMIT
from translation_tool.translation_db.history_timeline import (
    HistoryEvent,
    HistoryFilter,
    HistoryPage,
    read_events,
    read_page,
)
from translation_tool.translation_db.protected_entries import (
    PROTECTED_LIST_NAME,
    read_list_file,
)
from translation_tool.translation_db.source_catalog import BUILTIN_SOURCES

BEFORE = "before"
AFTER = "after"
_BUILTIN_CODES = frozenset(source.code for source in BUILTIN_SOURCES)


class HistoryRestoreError(ValueError):
    """這筆歷史不能回復；訊息可直接顯示給使用者。"""


class HistoryRestoreChanged(HistoryRestoreError):
    """預覽之後資料有變動，沒有寫入。"""


@dataclass(frozen=True)
class EffectiveText:
    """生效的譯文與它的來源。"""

    zh_tw: str
    source: int
    review_status: str | None


@dataclass(frozen=True)
class HistoryRestorePreview:
    """``problem`` 有內容時不能套用。"""

    event: HistoryEvent
    side: str
    source: int
    current: SourceState
    target: SourceState
    effective_before: EffectiveText | None
    effective_after: EffectiveText | None
    problem: str
    token: str

    @property
    def entry_id(self) -> int:
        return self.event.entry.entry_id


@dataclass(frozen=True)
class _Row:
    source: int
    zh_tw: str
    zh_cn: str
    checker: str
    review_status: str | None
    revision: int

    @property
    def state(self) -> SourceState:
        return SourceState(True, self.zh_tw, self.checker, self.review_status or None)


def _translations(conn: sqlite3.Connection, entry_id: int) -> dict[int, _Row]:
    return {
        row[0]: _Row(*row)
        for row in conn.execute(
            "SELECT source, zh_tw, zh_cn, checker, review_status, revision "
            "FROM translation WHERE entry_id=? ORDER BY source",
            (entry_id,),
        )
    }


def _reread(
    conn: sqlite3.Connection, seen: HistoryEvent
) -> tuple[HistoryEvent, list[int]]:
    """重新讀取畫面上看到的那筆紀錄，以及能看出條目被刪除又放回的計數。

    條目編號與歷史編號都會被重複使用，所以條目身分、原文與紀錄的每個欄位都要相同。
    """
    events = read_events(conn, seen.entry.entry_id, merge_copies=False)
    for event in events:
        if (event.entry, event.table, event.row_id, event.raw) == (
            seen.entry,
            seen.table,
            seen.row_id,
            seen.raw,
        ):
            last = max((e.row_id for e in events if e.archived_at), default=0)
            return event, [len(events), last]
    now = events[0].entry if events else seen.entry
    if now.identity == seen.entry.identity and now.en_us != seen.entry.en_us:
        raise HistoryRestoreChanged(
            "這個條目的原文已經改變。請關閉視窗並重新整理，對照新的原文後再處理"
        )
    raise HistoryRestoreChanged("這筆歷史已經移到封存、改變或不存在，請重新載入歷史")


def _protection_state(conn: sqlite3.Connection, path: Path) -> str | None:
    """保護清單的版本：啟用資料庫內保護時是啟用紀錄，否則是清單檔的內容摘要。"""
    listing = path.with_name(PROTECTED_LIST_NAME)
    if protection_enabled(conn) or not listing.is_file():
        return protection_marker(conn)
    return hashlib.sha256(listing.read_bytes()).hexdigest()


def _is_protected(conn: sqlite3.Connection, path: Path, entry_id: int) -> bool:
    if protection_enabled(conn):
        return is_listed(conn, entry_id)
    listing = path.with_name(PROTECTED_LIST_NAME)
    return entry_id in read_list_file(listing)


def _problem(
    conn: sqlite3.Connection,
    path: Path,
    entry_id: int,
    row: _Row | None,
    target: SourceState,
) -> str:
    """證據完整但目前不能回復的原因。"""
    archive = archive_status(conn)
    if archive.problem:
        return f"歷史封存異常（{archive.problem}），已停止寫入，所以不能回復"
    if (row.state if row else ABSENT) == target:
        return "目前已經是這個內容，不需要回復"
    if _is_protected(conn, path, entry_id):
        return "這個條目在保護清單內，不能回復"
    if row is not None and row.zh_cn and not target.exists:
        return "這個來源目前存有簡中內容，歷史沒有保存它，刪除後無法還原，所以不能回復"
    recorded = conn.execute(
        "SELECT COUNT(*) FROM history WHERE entry_id=?", (entry_id,)
    ).fetchone()[0]
    if recorded >= HISTORY_RETENTION_LIMIT and archive.state != STATE_ENABLED:
        return (
            "這個資料庫沒有啟用歷史封存，再寫入會永久刪除這個條目最舊的紀錄，所以沒有回復。"
            "可以把譯文帶入編輯器，自行決定是否儲存"
        )
    return ""


class HistoryRestoreMixin:
    """需要主類別提供 ``_tx``、``_read_transaction``、``_conn``、``path``、``_refresh``、``_stored_priority``、
    ``_priority_order``、``_database_identity`` 與 ``_load_source_catalog``。"""

    def history_page(
        self,
        entry_id: int,
        wanted: HistoryFilter | None = None,
        *,
        offset: int = 0,
        limit: int = 20,
        merge_copies: bool = True,
        identity: tuple[str, ...] | None = None,
        en_us: str | None = None,
    ) -> HistoryPage:
        """條目的完整歷史（現行與封存），新的在前。

        ``identity`` 是（類型、版本、模組、鍵），``en_us`` 是畫面上的原文；
        編號已經屬於其他條目，或原文已經不同時丟出例外。
        """
        with self._read_transaction():
            if identity is not None:
                check_identity(self._conn, entry_id, identity, en_us)
            return read_page(
                self._conn,
                entry_id,
                wanted or HistoryFilter(),
                offset=offset,
                limit=limit,
                merge_copies=merge_copies,
            )

    def check_entry_identity(
        self, entry_id: int, identity: tuple[str, ...], en_us: str
    ) -> None:
        """編號是否仍是同一個條目、原文也相同；不是就丟出 ``EntryIdentityChanged``。"""
        with self._read_transaction():
            check_identity(self._conn, entry_id, identity, en_us)

    def preview_history_restore(
        self, event: HistoryEvent, side: str
    ) -> HistoryRestorePreview:
        """回到這筆紀錄操作前（``before``）或操作後（``after``）的結果；只讀。"""
        with self._read_transaction():
            return self._restore_plan(self._conn, event, side)

    def apply_history_restore(
        self, preview: HistoryRestorePreview, *, actor: str = ""
    ) -> None:
        """套用預覽；資料和預覽時不同就丟出例外，不寫入。"""
        with self._tx(bump_generation_on_noop=False, keep_review=True) as conn:
            plan = self._restore_plan(conn, preview.event, preview.side)
            if plan.token != preview.token:
                raise HistoryRestoreChanged(
                    "預覽之後條目、歷史或設定有變動，沒有寫入。請重新預覽"
                )
            if plan.problem:
                raise HistoryRestoreError(plan.problem)
            _write(conn, plan, actor)
            self._refresh(conn, [plan.entry_id])
            if _effective(conn, plan.entry_id) != plan.effective_after:
                raise HistoryRestoreChanged("回復後的生效譯文和預覽不同，沒有寫入")

    def _restore_plan(
        self, conn: sqlite3.Connection, seen: HistoryEvent, side: str
    ) -> HistoryRestorePreview:
        if side not in (BEFORE, AFTER):
            raise ValueError(f"不支援的回復位置：{side}")
        event, recorded = _reread(conn, seen)
        entry_id = event.entry.entry_id
        problem = event.restore_problem(side)
        target = getattr(event.evidence, side)
        source = event.evidence.source
        if problem or target is None or source is None:
            raise HistoryRestoreError(f"{problem}，不能直接回復")
        catalog = self._load_source_catalog()
        if source not in _BUILTIN_CODES and source not in catalog.custom_codes:
            raise HistoryRestoreError(f"來源代碼 {source} 已不在登錄中，不能直接回復")
        rows = _translations(conn, entry_id)
        row = rows.get(source)
        priority = self._stored_priority(conn)
        facts: dict[str, Any] = {
            "database": self._database_identity(),
            "recorded": recorded,
            "event": [event.table, event.row_id, side, event.raw],
            "entry": conn.execute(
                "SELECT * FROM entry WHERE id=?", (entry_id,)
            ).fetchone(),
            "rows": [list(vars(item).values()) for item in rows.values()],
            "history": conn.execute(
                "SELECT id, batch, action, new_revision FROM history "
                "WHERE entry_id=? ORDER BY id",
                (entry_id,),
            ).fetchall(),
            "source": catalog.label(source),
            "priority": priority,
            "protection": _protection_state(conn, Path(self.path)),
            "archive": archive_fingerprint(conn)[1],
        }
        return HistoryRestorePreview(
            event=event,
            side=side,
            source=source,
            current=row.state if row else ABSENT,
            target=target,
            effective_before=_effective(conn, entry_id),
            effective_after=_effective_with(
                conn, entry_id, source, target, self._priority_order(priority)
            ),
            problem=_problem(conn, Path(self.path), entry_id, row, target),
            token=hashlib.sha256(
                json.dumps(facts, ensure_ascii=False).encode()
            ).hexdigest(),
        )


def _effective(conn: sqlite3.Connection, entry_id: int) -> EffectiveText | None:
    row = conn.execute(
        "SELECT zh_tw, source, review_status FROM effective WHERE entry_id=?",
        (entry_id,),
    ).fetchone()
    return EffectiveText(*row) if row else None


def _effective_with(
    conn: sqlite3.Connection,
    entry_id: int,
    source: int,
    target: SourceState,
    order: str,
) -> EffectiveText | None:
    """這個來源換成 ``target`` 後會生效的譯文；``order`` 是以 ``t`` 指譯文列的排序運算式。"""
    row = conn.execute(
        "WITH rows AS (SELECT source, zh_tw, checker, review_status FROM translation "
        "WHERE entry_id=?1 AND source<>?2 "
        "UNION ALL SELECT ?2, ?3, ?4, ?5 WHERE ?6) "
        "SELECT t.zh_tw, t.source, t.review_status FROM rows t WHERE t.zh_tw<>'' "
        f"ORDER BY {order} LIMIT 1",
        (
            entry_id,
            source,
            target.zh_tw,
            target.checker,
            target.review_status,
            target.exists,
        ),
    ).fetchone()
    return EffectiveText(*row) if row else None


def _write(conn: sqlite3.Connection, plan: HistoryRestorePreview, actor: str) -> None:
    """改寫這一個來源，並新增一筆自己也能再被回復的歷史。"""
    key = (plan.entry_id, plan.source)
    old = _translations(conn, plan.entry_id).get(plan.source)
    target = plan.target
    if not target.exists:
        conn.execute("DELETE FROM translation WHERE entry_id=? AND source=?", key)
    elif old is None:
        conn.execute(
            "INSERT INTO translation (entry_id, source, zh_tw, checker, review_status) "
            "VALUES (?,?,?,?,?)",
            (*key, target.zh_tw, target.checker, target.review_status),
        )
    else:
        conn.execute(
            "UPDATE translation SET zh_tw=?, checker=?, review_status=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE entry_id=? AND source=?",
            (target.zh_tw, target.checker, target.review_status, *key),
        )
    new = _translations(conn, plan.entry_id).get(plan.source)
    place = "封存" if plan.event.archived_at else "歷史"
    side = "前" if plan.side == BEFORE else "後"
    conn.execute(
        "INSERT INTO history (entry_id, batch, actor, action, old_zh_tw, new_zh_tw, "
        "note, prev_checker, prev_review_status, new_checker, new_review_status, "
        "prev_revision, new_revision, source_id) "
        "VALUES (?,?,?,'revert',?,?,?,?,?,?,?,?,?,?)",
        (
            plan.entry_id,
            uuid.uuid4().hex,
            actor,
            old.zh_tw if old else "",
            new.zh_tw if new else "",
            f"回到{place} #{plan.event.row_id} 操作{side}的內容",
            old.checker if old else None,
            old.review_status if old else None,
            new.checker if new else None,
            new.review_status if new else None,
            old.revision if old else None,
            new.revision if new else None,
            plan.source,
        ),
    )


__all__ = [
    "AFTER",
    "BEFORE",
    "EffectiveText",
    "HistoryRestoreChanged",
    "HistoryRestoreError",
    "HistoryRestoreMixin",
    "HistoryRestorePreview",
]
