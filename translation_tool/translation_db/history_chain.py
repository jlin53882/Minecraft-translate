"""判斷譯文列在「改過又還原」之後，是否回到某一次寫入剛完成時的狀態。

修訂序號只會往前，還原後的內容雖然相同，序號也是新的。這裡沿著還原紀錄逐步往回走，
每一步都要有對應的歷史紀錄且序號相接；少一筆就視為無法證明，由呼叫端拒絕還原。
只比對文字與審核狀態不夠：別人改成其他內容再改回來，看起來也會一樣。
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

CONTENT_FIELDS = (
    "batch",
    "at",
    "actor",
    "action",
    "old_zh_tw",
    "new_zh_tw",
    "prev_manual",
    "prev_checker",
    "prev_review_status",
    "new_checker",
    "new_review_status",
    "prev_revision",
    "new_revision",
    "source_id",
    "repair_prev_zh_tw",
)
_REVERT_NOTE = re.compile(r"(?:批次)?還原(?:審核標記)? #(\d+)")
_NUMBERED_NOTE = re.compile(r"((?:批次)?還原(?:審核標記)? #|回到歷史 #)(\d+)(.*)")
_LOST_NOTE = re.compile(r"(.*#)（原編號 \d+，記錄已移出）(.*)")


def renumber_note(note: str | None, numbers: Mapping[int, int]) -> str | None:
    """歷史換編號（``numbers``：條目每一筆的原編號 → 目前編號）後，備註要指向同一筆。

    指向的記錄已經不在現行歷史時，那個編號之後可能屬於別筆，所以寫明是原編號，
    也不再當成還原鏈的一步（見 ``is_state_after``）。
    """
    match = _NUMBERED_NOTE.fullmatch(note or "")
    if match is None:
        return note
    number = numbers.get(int(match[2]))
    target = f"（原編號 {match[2]}，記錄已移出）" if number is None else str(number)
    return f"{match[1]}{target}{match[3]}"


def unnumbered_note(note: str | None) -> str | None:
    """去掉備註指向的編號：同一筆紀錄放回或合併後可能換編號，比對內容時不能算不同。"""
    match = _NUMBERED_NOTE.fullmatch(note or "")
    if match is not None:
        return f"{match[1]}{match[3]}"
    match = _LOST_NOTE.fullmatch(note or "")
    return f"{match[1]}{match[2]}" if match else note


def noted_number(note: str | None) -> int | None:
    """備註指向的歷史編號；沒有指向別筆時是 ``None``。"""
    match = _NUMBERED_NOTE.fullmatch(note or "")
    return int(match[2]) if match else None


def has_revision(row: Mapping[str, Any]) -> bool:
    """有修訂序號（全庫唯一）時，內容相同就確定是同一次操作。"""
    return row.get("new_revision") is not None or row.get("prev_revision") is not None


def content(row: Mapping[str, Any]) -> tuple:
    """一筆歷史的內容，不含編號；備註指向的編號也不算。"""
    return (
        *(row.get(name) for name in CONTENT_FIELDS),
        unnumbered_note(row.get("note")),
    )


def write_ranks(
    rows: Sequence[Mapping[str, Any]], numbers: Sequence[int], owners: Sequence[Any]
) -> list[tuple[int, int, int]]:
    """同一秒的歷史記錄用來比較先後的值；不同秒的不可互比。

    ``numbers`` 是各筆的歷史編號，``owners`` 是原本所屬的條目。平常編號就是寫入的先後。清理還原或
    合併換過編號、編號被重用之後，會和全庫遞增、不會更改的修訂序號矛盾，那一秒就改用修訂序號；
    清掉譯文的記錄沒有新的序號，排在同一個條目裡編號較小的寫入之後。
    """
    seconds: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        seconds[row["at"]].append(index)
    ranks = list(numbers)
    revisions = _revision_ranks(rows)
    for indexes in seconds.values():
        indexes.sort(key=lambda index: numbers[index])
        if not _contradicts(rows, indexes, revisions):
            continue
        by_owner: dict[Any, list[int]] = defaultdict(list)
        for index in indexes:
            by_owner[owners[index]].append(index)
        for own in by_owner.values():
            in_order = not _contradicts(rows, own, revisions)
            latest = 0
            for index in own:
                rank = revisions[index]
                if in_order and rows[index]["new_revision"] is None:
                    rank = max(rank, latest | 1)
                latest = max(latest, rank)
                ranks[index] = rank
    # 不同操作可能重用過同一個編號，這時以修訂序號分先後
    return list(zip(ranks, numbers, revisions, strict=True))


def _contradicts(
    rows: Sequence[Mapping[str, Any]], indexes: Sequence[int], revisions: Sequence[int]
) -> bool:
    """這些記錄的順序是否和修訂序號矛盾。

    寫入的序號一定大於先前所有的寫入，以及先前清除所清掉的寫入。
    """
    latest = 0
    for index in indexes:
        if rows[index]["new_revision"] is not None and revisions[index] < latest:
            return True
        latest = max(latest, revisions[index])
    return False


def _revision_ranks(rows: Sequence[Mapping[str, Any]]) -> list[int]:
    """修訂序號換成可比較的數值。

    清掉譯文的記錄沒有新序號，排在它清掉的那次寫入之後；同一批的寫入在同一個交易裡完成，
    所以也排在那一批的其他寫入之後。
    """
    batches = {row["new_revision"]: row["batch"] for row in rows}
    ends: dict[str, int] = defaultdict(int)
    for row in rows:
        if row["batch"] and row["new_revision"] is not None:
            ends[row["batch"]] = max(ends[row["batch"]], row["new_revision"])
    ranks = []
    for row in rows:
        revision = row["new_revision"]
        if revision is None:
            cleared = row["prev_revision"] or 0
            ends_at = ends.get(batches.get(cleared), 0) if cleared else 0
            ranks.append(2 * max(cleared, ends_at) + 1)
        else:
            ranks.append(2 * revision)
    return ranks


def is_state_after(
    conn: sqlite3.Connection,
    entry_id: int,
    source: int,
    current_revision: int,
    target_revision: int,
    *,
    manual_source: int,
) -> bool:
    """目前的列是否等同 ``target_revision`` 剛寫入時的狀態。

    ``manual_source`` 是歷史紀錄沒有記來源時代表的來源。
    """
    revision = current_revision
    while revision != target_revision:
        # 修訂序號全庫遞增，還原後的序號一定比較大；往回走到目標之前就代表對不上
        if revision < target_revision:
            return False
        undo = conn.execute(
            "SELECT note FROM history WHERE entry_id=? AND COALESCE(source_id, ?)=? "
            "AND new_revision=? AND action IN ('revert', 'batch_revert')",
            (entry_id, manual_source, source, revision),
        ).fetchone()
        match = _REVERT_NOTE.fullmatch(undo[0] or "") if undo else None
        if match is None:
            return False
        # 還原成功代表當時的狀態等同被還原的那次寫入，所以現在等同那次寫入之前
        undone = conn.execute(
            "SELECT prev_revision FROM history WHERE id=? AND entry_id=? "
            "AND COALESCE(source_id, ?)=?",
            (int(match[1]), entry_id, manual_source, source),
        ).fetchone()
        if undone is None or undone[0] is None or undone[0] >= revision:
            return False
        revision = undone[0]
    return True
