"""還原歷史記錄的一次更新。

畫面要還原時使用 ``RevertTicket``：在顯示或寫入當時記下那筆記錄、條目身分、資料庫與批次範圍，
按下按鈕後在寫入交易內逐項核對。歷史編號與條目編號都會被重複使用，只憑編號可能還原到別的條目。
一次更新可能寫了多個條目，也可能同時退回其他來源的審核標記；任何一項還原不了就整批不寫入。
只要回到單一來源的某一筆記錄時，改用 ``history_restore``。
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from collections.abc import Sequence
from typing import NamedTuple

from translation_tool.translation_db.entry_identity import (
    IDENTITY,
    EntryIdentityChanged,
    check_identity,
)
from translation_tool.translation_db.history_chain import is_state_after
from translation_tool.translation_db.models import (
    BatchRevertResult,
    EntryRow,
    HistoryRow,
    RevertTicket,
)
from translation_tool.translation_db.schema import SRC_AI_REPAIR, SRC_MANUAL

REPAIR_ACTIONS = ("quality_repair", "quality_repair_review")
UPDATE_ACTIONS = ("manual", "review", "review_unmark", "smart_review_apply")
REPLACE_ACTIONS = ("batch_replace",)
_ACTION_GROUPS = {
    action: group
    for group in (REPAIR_ACTIONS, UPDATE_ACTIONS, REPLACE_ACTIONS)
    for action in group
}
# 畫面上每筆記錄都要算摘要；超過這個筆數的批次改記資料世代，之後有任何寫入就要重新整理
_DIGEST_LIMIT = 2000
_GENERATION = "generation:"
_SINGLE_ENTRY_HINT = "要還原單一條目，請到該條目按「查看完整歷史」"
_HISTORY_ROW_SQL = (
    "id, batch, at, actor, action, old_zh_tw, new_zh_tw, note, prev_manual, "
    "prev_checker, prev_review_status, new_checker, new_review_status, "
    "prev_revision, new_revision, source_id"
)


class RevertChanged(ValueError):
    """記錄、條目或資料庫和畫面上的不同，沒有寫入；訊息可直接顯示給使用者。"""


class _Record(NamedTuple):
    id: int
    entry_id: int
    batch: str
    action: str
    old_zh_tw: str
    new_zh_tw: str
    prev_manual: str | None
    source_id: int | None
    prev_checker: str | None
    prev_review_status: str | None
    new_checker: str | None
    new_review_status: str | None
    prev_revision: int | None
    new_revision: int | None
    repair_prev_zh_tw: str | None


class _Current(NamedTuple):
    zh_tw: str
    checker: str
    review_status: str | None
    revision: int


class _Target(NamedTuple):
    """還原後的內容；``zh_tw`` 是 ``None`` 代表刪除這一列。"""

    zh_tw: str | None
    checker: str | None
    review_status: str | None
    logged_text: str


def _current(conn: sqlite3.Connection, entry_id: int, source: int) -> _Current | None:
    row = conn.execute(
        "SELECT zh_tw, checker, review_status, revision FROM translation "
        "WHERE entry_id=? AND source=?",
        (entry_id, source),
    ).fetchone()
    return _Current(*row) if row else None


def _repair_target(
    conn: sqlite3.Connection, record: _Record, cur: _Current
) -> _Target | None:
    """修復前的內容；目前內容不是那次修復的結果時回傳 ``None``。"""
    source = record.source_id
    if (
        source is None
        or cur.zh_tw != record.new_zh_tw
        or (cur.checker, cur.review_status)
        != (record.new_checker, record.new_review_status)
    ):
        return None
    if record.new_revision is not None and not is_state_after(
        conn,
        record.entry_id,
        source,
        cur.revision,
        record.new_revision,
        manual_source=SRC_MANUAL,
    ):
        return None
    text = record.old_zh_tw
    if source == SRC_AI_REPAIR and record.repair_prev_zh_tw is not None:
        text = record.repair_prev_zh_tw
    if source == SRC_AI_REPAIR and record.prev_revision is None:
        return _Target(None, "", None, text)
    return _Target(text, record.prev_checker or "", record.prev_review_status, text)


def _is_latest_update(
    conn: sqlite3.Connection, record: _Record, source: int, cur: _Current
) -> bool:
    """這一列是否仍是那次更新寫入的結果。"""
    if cur.zh_tw != record.new_zh_tw:
        return False
    if record.new_revision is not None:
        # 序號全庫遞增，A→B→C→B 不會讓舊紀錄看起來又是最新；
        # 只有逐步還原回來、紀錄相接的才算同一個狀態。
        if not is_state_after(
            conn,
            record.entry_id,
            source,
            cur.revision,
            record.new_revision,
            manual_source=SRC_MANUAL,
        ):
            return False
    elif (
        record.action in REPLACE_ACTIONS
        or conn.execute(
            # 舊記錄沒有序號：之後不能有任何已知的改動
            "SELECT 1 FROM history WHERE entry_id=? AND id>? "
            "AND action IN ('manual','review','review_unmark','smart_review_apply','revert','batch_replace',"
            "'batch_revert','quality_repair','quality_repair_review') LIMIT 1",
            (record.entry_id, record.id),
        ).fetchone()
    ):
        return False
    if record.new_review_status is not None:
        return (cur.checker, cur.review_status) == (
            record.new_checker,
            record.new_review_status,
        )
    if record.action in REPLACE_ACTIONS:
        return False  # 批次取代一定有完整的狀態紀錄
    # 舊 history 沒有狀態快照，只能還原未被新版操作改動的舊列
    return cur.review_status in (None, "legacy_unknown")


def _update_target(
    conn: sqlite3.Connection, record: _Record, cur: _Current
) -> _Target | None:
    """更新前的內容；之後又被改過，或記錄不足以還原時回傳 ``None``。"""
    # 審核不改變來源：history 記錄實際被改的來源，舊紀錄一律是人工
    source = SRC_MANUAL if record.source_id is None else record.source_id
    if not _is_latest_update(conn, record, source, cur):
        return None
    unmark = record.action == "review_unmark"
    if record.prev_manual is None:
        return _Target(None, None, None, "")
    if not unmark and None in (record.prev_checker, record.prev_review_status):
        return None  # 不虛構舊 checker／審核狀態，避免改變有效譯文排序
    status = record.prev_review_status
    if unmark and status == "legacy_unknown":
        status = None
    return _Target(record.prev_manual, record.prev_checker, status, record.prev_manual)


def _write_target(
    conn: sqlite3.Connection,
    record: _Record,
    source: int,
    cur: _Current,
    target: _Target,
    batch: str,
) -> None:
    """寫回 ``target``，並留下一筆還原記錄。"""
    key = (record.entry_id, source)
    action, note = (
        ("batch_revert", "批次還原")
        if record.action in REPLACE_ACTIONS
        else ("revert", "還原")
    )
    if target.zh_tw is None:
        conn.execute("DELETE FROM translation WHERE entry_id=? AND source=?", key)
    else:
        conn.execute(
            "UPDATE translation SET zh_tw=?, checker=?, review_status=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE entry_id=? AND source=?",
            (target.zh_tw, target.checker, target.review_status, *key),
        )
    restored = _current(conn, *key)
    conn.execute(
        "INSERT INTO history (entry_id, batch, action, old_zh_tw, new_zh_tw, "
        "note, prev_checker, prev_review_status, new_checker, new_review_status, "
        "prev_revision, new_revision, source_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            record.entry_id,
            batch,
            action,
            record.new_zh_tw,
            target.logged_text,
            f"{note} #{record.id}",
            cur.checker,
            cur.review_status,
            restored.checker if restored else target.checker,
            restored.review_status if restored else None,
            cur.revision,
            restored.revision if restored else None,
            source,
        ),
    )


def _batch_where(history_id: int, batch: str) -> tuple[str, str | int]:
    """同一次更新的篩選條件；沒有批次編號的舊記錄自成一批。"""
    return ("batch", batch) if batch else ("id", history_id)


def _batch_size(conn: sqlite3.Connection, history_id: int, batch: str) -> int:
    where, value = _batch_where(history_id, batch)
    return conn.execute(
        f"SELECT COUNT(*) FROM history WHERE {where}=?", (value,)
    ).fetchone()[0]


def _batch_digest(conn: sqlite3.Connection, history_id: int, batch: str) -> str:
    """整個批次每一筆記錄與所屬條目身分、原文的摘要。

    沒有修訂序號的舊記錄看不出譯文改過又改回來，另外納入譯文目前的序號。
    """
    where, value = _batch_where(history_id, batch)
    digest = hashlib.sha256()
    for row in conn.execute(
        f"SELECT h.*, {', '.join(f'e.{name}' for name in IDENTITY)}, e.en_us, "
        "CASE WHEN h.new_revision IS NULL THEN (SELECT t.revision FROM translation t "
        "WHERE t.entry_id=h.entry_id AND t.source=COALESCE(h.source_id, ?)) END "
        f"FROM history h LEFT JOIN entry e ON e.id=h.entry_id WHERE h.{where}=? "
        "ORDER BY h.id",
        (SRC_MANUAL, value),
    ):
        digest.update(repr(row).encode("utf-8", "surrogatepass"))
    return digest.hexdigest()


def _archived_part(conn: sqlite3.Connection, batch: str) -> bool:
    """這個批次是否有記錄已經移到封存，而且沒有放回來。

    清理後還原的條目在現行與封存各有一份。有修訂序號（全庫唯一）時比對序號；沒有序號的舊記錄
    比對條目身分與內容，對不上就當作不完整。
    """
    if (
        not batch
        or conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_archive'"
        ).fetchone()
        is None
    ):
        return False
    old = (
        "action, at, old_zh_tw, new_zh_tw, prev_manual, source_id FROM {} "
        "WHERE batch=? AND new_revision IS NULL"
    )
    identity = ", ".join(IDENTITY)
    joined = "history JOIN entry ON entry.id=history.entry_id"
    return any(
        not set(conn.execute(archived, (batch,))) <= set(conn.execute(live, (batch,)))
        for archived, live in (
            tuple(
                f"SELECT new_revision FROM {table} "
                "WHERE batch=? AND new_revision IS NOT NULL"
                for table in ("history_archive", "history")
            ),
            tuple(
                f"SELECT {identity}, {old.format(table)}"
                for table in ("history_archive", joined)
            ),
        )
    )


class HistoryRevertMixin:
    """需要主類別提供 ``_tx``、``_conn``、``_refresh``、``_restore_cleared_reviews``、
    ``_cache_generation`` 與 ``_database_identity``。"""

    def _batch_ticket(
        self, conn: sqlite3.Connection, batch: str
    ) -> RevertTicket | None:
        """剛寫入的批次的還原憑據，在寫入的同一個交易內呼叫；沒有可還原的記錄時回傳 ``None``。"""
        row = conn.execute(
            f"SELECT {_HISTORY_ROW_SQL}, entry_id FROM history WHERE batch=? "
            f"AND action IN ({','.join('?' * len(_ACTION_GROUPS))}) LIMIT 1",
            (batch, *_ACTION_GROUPS),
        ).fetchone()
        if row is None:
            return None
        entry = conn.execute(
            f"SELECT {', '.join(IDENTITY)}, en_us FROM entry WHERE id=?", (row[-1],)
        ).fetchone()
        return RevertTicket(
            self._database_identity(),
            row[-1],
            tuple(entry[:-1]),
            entry[-1],
            HistoryRow(*row[:-1]),
            _batch_size(conn, row[0], batch),
            _batch_digest(conn, row[0], batch),
        )

    def _entry_tickets(
        self, conn: sqlite3.Connection, entry: EntryRow, history: Sequence[HistoryRow]
    ) -> dict[int, RevertTicket]:
        """條目目前顯示的各筆記錄的還原憑據，以歷史編號為鍵。"""
        records = [row for row in history if row.action in _ACTION_GROUPS]
        # 唯讀開啟的舊版資料庫沒有修訂序號或來源欄位，也不能還原
        readable = (
            self.has_translation_revision
            and self.has_history_revision
            and self.has_history_source
        )
        if not records or not readable:
            return {}
        database = self._database_identity()
        identity = (entry.kind, entry.mc_version, entry.mod_id, entry.key)
        tickets = {}
        for row in records:
            size = _batch_size(conn, row.id, row.batch)
            scope = (
                _GENERATION + self._cache_generation()
                if size > _DIGEST_LIMIT
                else _batch_digest(conn, row.id, row.batch)
            )
            tickets[row.id] = RevertTicket(
                database, entry.id, identity, entry.en_us, row, size, scope
            )
        return tickets

    def revert_update(self, ticket: RevertTicket) -> int:
        """還原畫面上的那一次更新（含同一批次的其他條目），回傳還原的條目數。

        記錄、條目、資料庫或批次範圍和畫面上的不同，或批次中有任何一筆已經無法還原時
        丟出例外，不寫入任何一筆。
        """
        record = ticket.record
        with self._tx(bump_generation_on_noop=False, keep_review=True) as conn:
            self._check_ticket(conn, ticket)
            where, value = _batch_where(record.id, record.batch)
            wanted = dict(
                conn.execute(
                    f"SELECT action, COUNT(*) FROM history WHERE {where}=? GROUP BY action",
                    (value,),
                )
            )
            done, reviews = self._revert_records(conn, where, value, record.action)
            total = sum(wanted.get(a, 0) for a in _ACTION_GROUPS[record.action])
            if len(done) != total:
                raise RevertChanged(
                    f"這次更新共 {total} 筆，其中 {total - len(done)} 筆之後又被修改，"
                    f"或記錄不足以還原，所以整批都沒有還原。{_SINGLE_ENTRY_HINT}"
                )
            if reviews != wanted.get("review_clear", 0):
                raise RevertChanged(
                    "這次更新退回過其他來源的審核標記，那些來源之後又被修改，"
                    f"所以整批都沒有還原。{_SINGLE_ENTRY_HINT}"
                )
        return len(done)

    def _check_ticket(self, conn: sqlite3.Connection, ticket: RevertTicket) -> None:
        """畫面上的更新是否仍是資料庫裡的同一次，而且記錄完整。"""
        if self._database_identity() != ticket.database:
            raise RevertChanged("資料庫已經切換或更換，沒有還原。請重新整理後再操作")
        try:
            check_identity(conn, ticket.entry_id, ticket.identity, ticket.en_us)
        except EntryIdentityChanged as exc:
            raise RevertChanged(str(exc)) from exc
        record = ticket.record
        row = conn.execute(
            f"SELECT {_HISTORY_ROW_SQL} FROM history WHERE id=? AND entry_id=?",
            (record.id, ticket.entry_id),
        ).fetchone()
        if row is None or HistoryRow(*row) != record:
            raise RevertChanged(
                "這筆記錄已經移到封存、改變或不存在，沒有還原。請重新整理後再操作"
            )
        if ticket.scope.startswith(_GENERATION):
            if ticket.scope != _GENERATION + self._cache_generation():
                raise RevertChanged(
                    f"這次更新共 {ticket.batch_size} 筆，顯示之後資料庫又有寫入，沒有還原。"
                    "請重新整理後再操作"
                )
        elif ticket.scope != _batch_digest(conn, record.id, record.batch):
            raise RevertChanged(
                "同一次更新的其他記錄或條目原文已經改變，所以整批都沒有還原。"
                f"{_SINGLE_ENTRY_HINT}"
            )
        if _archived_part(conn, record.batch):
            raise RevertChanged(
                "同一次更新的部分記錄已經移到封存或不存在，所以整批都沒有還原。"
                f"{_SINGLE_ENTRY_HINT}"
            )

    def revert(self, history_id: int, *, whole_batch: bool = True) -> int:
        """依目前的歷史編號還原，略過之後又被改過的條目，回傳實際還原的條目數。

        編號會被重複使用：只能用於剛從資料庫讀到的編號，畫面上的操作用 :meth:`revert_update`。
        """
        with self._tx(bump_generation_on_noop=False, keep_review=True) as conn:
            row = conn.execute(
                "SELECT batch, action FROM history WHERE id=?", (history_id,)
            ).fetchone()
            if row is None or row[1] in REPLACE_ACTIONS:
                return 0
            where, value = (
                ("batch", row[0]) if whole_batch and row[0] else ("id", history_id)
            )
            return len(self._revert_records(conn, where, value, row[1])[0])

    def revert_batch_replace(self, batch_id: str) -> BatchRevertResult:
        """還原一次批次取代中仍維持當時結果的條目，保留較新的編輯。"""
        if not batch_id:
            raise ValueError("沒有批次編號的舊記錄彼此無關，不能整批還原")
        with self._tx(bump_generation_on_noop=False, keep_review=True) as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM history WHERE batch=? AND action='batch_replace'",
                (batch_id,),
            ).fetchone()[0]
            done, _reviews = self._revert_records(
                conn, "batch", batch_id, "batch_replace"
            )
        return BatchRevertResult(len(done), total - len(done), total)

    def _revert_records(
        self, conn: sqlite3.Connection, where: str, value: str | int, action: str
    ) -> tuple[list[int], int]:
        """還原符合的記錄（新的在前），回傳（還原的條目編號, 復原的審核標記數）。"""
        actions = _ACTION_GROUPS.get(action, UPDATE_ACTIONS)
        repair = actions is REPAIR_ACTIONS
        find_target = _repair_target if repair else _update_target
        records = conn.execute(
            f"SELECT {', '.join(_Record._fields)} FROM history "
            f"WHERE action IN ({','.join('?' * len(actions))}) AND {where}=? "
            "ORDER BY id DESC",
            (*actions, value),
        ).fetchall()
        done: list[int] = []
        reviews = 0
        batch = uuid.uuid4().hex
        for row in records:
            record = _Record(*row)
            source = SRC_MANUAL if record.source_id is None else record.source_id
            cur = _current(conn, record.entry_id, source)
            target = find_target(conn, record, cur) if cur else None
            if cur is None or target is None:
                continue
            _write_target(conn, record, source, cur, target, batch)
            if not repair:
                reviews += self._restore_cleared_reviews(
                    conn, record.batch, record.entry_id
                )
            done.append(record.entry_id)
        self._refresh(conn, done)
        return done, reviews


__all__ = ["HistoryRevertMixin", "RevertChanged"]
