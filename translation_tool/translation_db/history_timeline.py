"""一個條目的完整歷史：現行紀錄、封存紀錄、被合併條目的紀錄，以及其他原文的紀錄（只讀）。

* 封存以條目身分（類型、版本、模組、鍵）查詢，因為條目編號會被重複使用。
* 合併重複條目時，歷史會先複製到保留的條目再刪除原條目；復原合併又會重建。所以同一次操作可能有
  多份內容相同的紀錄。只有帶修訂序號（全庫唯一）且所有欄位相同的才確定是同一次操作，可以折疊；
  折疊只影響顯示，``merge_copies=False`` 會列出每一份原始紀錄。
* 同一個身分可能刪除後重建，清理也可能把較早的那一代放回來。最後一次刪除（或封存中斷）之前封存的
  紀錄，只有內容和目前條目自己的紀錄相同時才確定屬於它。
* 合併紀錄記下當時兩個封存表的最大編號，之後才封存的紀錄屬於用同一個鍵重建的條目。沒有這個編號的
  合併紀錄只能比時間：同一秒封存、又不在合併快照裡的，標示為無法判定。
* 從別的條目併入、屬於已刪除的舊條目、或無法確定屬於哪一代的紀錄，都只能查看。
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from translation_tool.translation_db.entry_identity import IDENTITY
from translation_tool.translation_db.history_archive import (
    STATE_ENABLED,
    ArchiveStatus,
    missing_columns,
)
from translation_tool.translation_db.history_archive import status as archive_status
from translation_tool.translation_db.history_chain import unnumbered_note
from translation_tool.translation_db.history_evidence import Evidence, read_evidence

KIND_ENTRY = "history"
KIND_VARIANT = "variant_history"
_FIELDS = (
    "batch",
    "at",
    "actor",
    "action",
    "old_zh_tw",
    "new_zh_tw",
    "prev_manual",
    "note",
    "prev_checker",
    "prev_review_status",
    "new_checker",
    "new_review_status",
    "prev_revision",
    "new_revision",
    "source_id",
    "repair_prev_zh_tw",
)
_VARIANT_FIELDS = (
    "batch",
    "at",
    "actor",
    "action",
    "source",
    "old_zh_tw",
    "new_zh_tw",
    "old_review_status",
    "new_review_status",
)
_FOREVER = "9999"  # 比任何時間字串都大
_SAME_SECOND = (
    "這筆紀錄和條目合併在同一秒封存，無法判定屬於被合併的條目，"
    "還是之後用同一個鍵重建的條目"
)
_MAX_ID = 2**63 - 1
_VARIANT_ONLY = "其他原文的歷史只提供查看"
_FOREIGN = "這筆紀錄來自被合併的條目，不能證明目前條目的內容"
_EARLIER = "這筆紀錄早於目前條目建立的時間，屬於已刪除的舊條目"
_UNPROVEN = "這筆紀錄封存之後，條目曾被刪除或封存曾中斷，無法排除它屬於已刪除的舊條目"


@dataclass(frozen=True)
class EntryRef:
    """條目編號、身分與讀取時的原文；編號會被重複使用，原文也可能被匯入更新。"""

    entry_id: int
    kind: str
    mc_version: str
    mod_id: str
    key: str
    en_us: str

    @property
    def identity(self) -> tuple[str, ...]:
        return self.kind, self.mc_version, self.mod_id, self.key


@dataclass(frozen=True)
class HistoryEvent:
    """一筆歷史。``table``／``row_id`` 是紀錄所在的資料表與主鍵，``raw`` 是所有原始欄位。"""

    entry: EntryRef  # 查詢的條目
    table: str
    row_id: int
    raw: dict[str, Any]
    evidence: Evidence
    view_only: str = ""  # 只能查看的原因；空字串表示依 evidence 判斷
    origin: tuple[str, ...] = ()  # 來自其他條目時的身分
    archived_at: str = ""
    archive_reason: str = ""
    copies: int = 1  # 折疊了幾份相同的紀錄

    @property
    def is_variant(self) -> bool:
        return self.table.startswith(KIND_VARIANT)

    @property
    def source(self) -> int | None:
        return self.raw["source"] if self.is_variant else self.evidence.source

    def restore_problem(self, side: str) -> str:
        """不能回到操作前（``before``）或操作後（``after``）的原因；可以就回傳空字串。"""
        if self.view_only:
            return self.view_only
        return getattr(self.evidence, f"{side}_problem")


@dataclass(frozen=True)
class HistoryFilter:
    """``since``／``until`` 是 UTC 時間字串，包含 ``since``、不含 ``until``；``batch`` 比對開頭。"""

    since: str = ""
    until: str = ""
    source: int | None = None
    batch: str = ""

    def accepts(self, event: HistoryEvent) -> bool:
        at = event.raw["at"]
        return (
            (not self.since or at >= self.since)
            and (not self.until or at < self.until)
            and (self.source is None or event.source == self.source)
            and (event.raw["batch"] or "").startswith(self.batch)
        )


@dataclass(frozen=True)
class HistoryPage:
    events: list[HistoryEvent]
    total: int  # 符合篩選的筆數
    recorded: int  # 未折疊、未篩選的紀錄數
    sources: tuple[int, ...]  # 這個條目的歷史出現過的來源
    archive: ArchiveStatus = field(default_factory=lambda: ArchiveStatus(""))


@dataclass(frozen=True)
class _Merge:
    """把一個身分併入別的條目的那次合併。"""

    order: int  # 合併紀錄的先後
    merged_at: str
    bounds: dict[str, int] | None  # 合併當時各封存表的最大編號；舊的合併紀錄沒有
    known: frozenset[tuple]  # 這次合併的快照裡，被併入的條目與其他原文的紀錄內容


@dataclass(frozen=True)
class _Merged:
    """合併紀錄中和一個條目有關的部分。"""

    absorbed: dict[
        tuple[str, ...], _Merge
    ]  # 目前仍併入這個條目的其他身分 -> 最後一次合併
    foreign: dict[tuple, tuple[str, ...]]  # 其他條目在合併前就有的紀錄 -> 原條目身分
    numbers: dict[tuple, int]  # 合併快照裡的紀錄 -> 最早的歷史編號

    def undecided(
        self, table: str, row: dict[str, Any], owner: tuple[str, ...]
    ) -> bool:
        """舊的合併紀錄沒有封存編號：同一秒封存的，只有合併快照裡有的才確定屬於被合併的條目。"""
        merge = self.absorbed.get(owner)
        if (
            merge is None
            or merge.bounds is not None
            or row["archived_at"] != merge.merged_at
        ):
            return False
        content = _content if table == "history_archive" else _variant_content
        return content(row) not in merge.known


def _rows(conn: sqlite3.Connection, sql: str, params: Iterable) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, tuple(params))
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor]


def _exists(conn: sqlite3.Connection, table: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    )


def _readable_archive(conn: sqlite3.Connection, table: str) -> bool:
    """封存表存在而且欄位完整；結構損壞時仍要能看現行歷史。"""
    return _exists(conn, table) and not missing_columns(conn, table)


def _content(raw: dict[str, Any]) -> tuple:
    return (
        *(raw.get(name) for name in _FIELDS if name != "note"),
        unnumbered_note(raw.get("note")),
    )


def _variant_content(raw: dict[str, Any]) -> tuple:
    return tuple(raw[name] for name in _VARIANT_FIELDS)


def _has_revision(raw: dict[str, Any]) -> bool:
    """有修訂序號（全庫唯一）時，內容相同就確定是同一次操作。"""
    return raw.get("new_revision") is not None or raw.get("prev_revision") is not None


def _merges(conn: sqlite3.Connection, identity: tuple[str, ...]) -> _Merged:
    """找出曾和這個條目合併的條目；一次合併之後再被合併的也要往回追。"""
    merged = _Merged({}, {}, {})
    if not _exists(conn, "duplicate_merge_batch"):
        return merged
    limits: dict[tuple[str, ...], float] = {identity: math.inf}
    pending = [identity]
    while pending:
        current = pending.pop()
        for order, group, payload, merged_at in _merge_groups(conn, current):
            snapshot = payload["snapshots"][group["id"]]
            _collect_history(snapshot, identity, merged)
            # 自己被併走之後，用同一個鍵重建的條目再併入的紀錄和這裡無關
            if order > limits[current] or group["id"] in payload.get(
                "restored_groups", ()
            ):
                continue
            survivor = group["entry_ids"].index(group["survivor_id"])
            if tuple(group["identities"][survivor]) != current:
                continue
            for other in map(tuple, group["identities"]):
                if other == identity or order <= limits.get(other, -1):
                    continue
                limits[other] = order
                pending.append(other)
                merged.absorbed[other] = _Merge(
                    order,
                    merged_at,
                    group.get("archive_bounds"),
                    _known_history(snapshot, other),
                )
    return merged


def _merge_groups(
    conn: sqlite3.Connection, identity: tuple[str, ...]
) -> list[tuple[int, dict, dict, str]]:
    """包含這個身分的合併：（先後, 組, 整批內容, 合併時間）。"""
    return [
        (order, group, payload, merged_at[:19].replace("T", " "))
        for order, text, merged_at in conn.execute(
            "SELECT rowid, payload, created_at FROM duplicate_merge_batch "
            "WHERE mc_version=? AND instr(payload, ?) > 0",
            (identity[1], json.dumps(identity[3], ensure_ascii=False)),
        )
        for payload in (json.loads(text),)
        for group in payload["groups"]
        if list(identity) in group["identities"]
    ]


def _snapshot_rows(snapshot: dict, table: str) -> list[dict[str, Any]]:
    data = snapshot.get(table) or {"columns": [], "rows": []}
    return [dict(zip(data["columns"], row, strict=True)) for row in data["rows"]]


def _snapshot_history(snapshot: dict) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    """合併快照裡的歷史：（原條目身分, 紀錄）。"""
    owners = {
        row["id"]: tuple(row[name] for name in IDENTITY)
        for row in _snapshot_rows(snapshot, "entry")
    }
    return [
        (owners[row["entry_id"]], row)
        for row in _snapshot_rows(snapshot, "history")
        if row["entry_id"] in owners
    ]


def _collect_history(snapshot: dict, identity: tuple, merged: _Merged) -> None:
    for owner, row in _snapshot_history(snapshot):
        content = _content(row)
        if owner != identity:
            merged.foreign.setdefault(content, owner)
        merged.numbers[content] = min(row["id"], merged.numbers.get(content, _MAX_ID))


def _known_history(snapshot: dict, owner: tuple[str, ...]) -> frozenset[tuple]:
    """這次合併時確定屬於 ``owner`` 的紀錄；其他原文的紀錄以整組為準。"""
    known = {_content(row) for who, row in _snapshot_history(snapshot) if who == owner}
    known.update(map(_variant_content, _snapshot_rows(snapshot, "variant_history")))
    return frozenset(known)


def _belongs_to_current(
    conn: sqlite3.Connection, rows: list[dict[str, Any]]
) -> Callable[[dict[str, Any]], bool]:
    """判斷同身分的紀錄是否確定屬於目前這一代條目；``rows`` 是這個身分的所有紀錄。

    現行紀錄，以及最後一次刪除與封存中斷之後才封存的紀錄一定是。更早封存的，
    只有和這些紀錄是同一次操作（條目被放回時會連同歷史一起放回）才算。
    """
    last_deleted, last_gap = _last_break(conn, rows)

    def settled(row: dict[str, Any]) -> bool:
        return "archive_id" not in row or (
            row["archive_id"] > last_deleted and row["archived_at"] > last_gap
        )

    own = {_content(row) for row in rows if settled(row)}
    return lambda row: settled(row) or (_has_revision(row) and _content(row) in own)


def _last_break(
    conn: sqlite3.Connection, rows: list[dict[str, Any]]
) -> tuple[int, str]:
    """最後一次刪除條目的封存編號，以及最後一次封存中斷結束的時間。"""
    deleted = [r["archive_id"] for r in rows if r.get("reason") == "entry_deleted"]
    archive = archive_status(conn)
    ends = [gap.get("to") or _FOREVER for gap in archive.gaps]
    if archive.state != STATE_ENABLED:
        ends.append(_FOREVER)  # 停用期間的刪除不會留下紀錄
    return max(deleted, default=0), max(ends, default="")


def _entry_events(
    conn: sqlite3.Connection, entry: dict[str, Any], ref: EntryRef, merged: _Merged
) -> list[HistoryEvent]:
    identity = ref.identity
    found = [
        (KIND_ENTRY, row["id"], row, identity)
        for row in _rows(conn, "SELECT * FROM history WHERE entry_id=?", (entry["id"],))
    ]
    if _readable_archive(conn, "history_archive"):
        for owner, merge in ((identity, None), *merged.absorbed.items()):
            found += [
                ("history_archive", row["archive_id"], row, owner)
                for row in _archived(conn, "history_archive", owner, merge)
            ]
    belongs = _belongs_to_current(
        conn, [row for _table, _id, row, owner in found if owner == identity]
    )
    events = []
    for table, row_id, row, owner in found:
        raw = {name: None for name in _FIELDS} | row
        origin = merged.foreign.get(_content(raw)) or (
            owner if owner != identity else ()
        )
        view_only = _FOREIGN if origin else ""
        if table == "history_archive" and merged.undecided(table, row, owner):
            view_only = _SAME_SECOND
        if not view_only and raw["at"] < entry["created_at"]:
            view_only = _EARLIER
        elif not view_only and not belongs(row):
            view_only = _UNPROVEN
        events.append(
            HistoryEvent(
                ref,
                table,
                row_id,
                raw,
                read_evidence(raw),
                view_only,
                origin,
                row.get("archived_at") or "",
                row.get("reason") or "",
            )
        )
    return events


def _archived(
    conn: sqlite3.Connection,
    table: str,
    identity: tuple[str, ...],
    merge: _Merge | None,
) -> list[dict[str, Any]]:
    """這個身分的封存；``merge`` 是它被併入的那次合併，之後封存的屬於重建的條目，不列入。"""
    bounds = merge.bounds if merge else None
    return _rows(
        conn,
        f"SELECT * FROM {table} WHERE kind=? AND mc_version=? AND mod_id=? AND key=? "
        "AND archived_at<=? AND archive_id<=?",
        (
            *identity,
            merge.merged_at if merge else _FOREVER,
            _MAX_ID if bounds is None else bounds.get(table, 0),
        ),
    )


def _variant_events(
    conn: sqlite3.Connection, ref: EntryRef, merged: _Merged
) -> list[HistoryEvent]:
    identity = ref.identity
    found = []
    if _exists(conn, KIND_VARIANT):
        found += [
            (KIND_VARIANT, row["id"], row, ())
            for row in _rows(
                conn,
                "SELECT h.*, v.en_us AS variant_en_us FROM entry_variant v "
                "JOIN variant_history h ON h.variant_id=v.id WHERE v.entry_id=?",
                (ref.entry_id,),
            )
        ]
    if _readable_archive(conn, "variant_history_archive"):
        for owner, merge in ((identity, None), *merged.absorbed.items()):
            found += [
                (
                    "variant_history_archive",
                    row["archive_id"],
                    row,
                    owner if owner != identity else (),
                )
                for row in _archived(conn, "variant_history_archive", owner, merge)
            ]
    return [
        HistoryEvent(
            ref,
            table,
            row_id,
            row,
            Evidence(row["source"]),
            _SAME_SECOND
            if origin and merged.undecided(table, row, origin)
            else _VARIANT_ONLY,
            origin,
            row.get("archived_at") or "",
            row.get("reason") or "",
        )
        for table, row_id, row, origin in found
    ]


def _fold(events: list[HistoryEvent]) -> list[HistoryEvent]:
    """折疊確定是同一次操作的副本，優先保留現行紀錄。"""
    kept: dict[tuple, HistoryEvent] = {}
    result: list[HistoryEvent | tuple] = []
    for event in events:
        raw = event.raw
        if event.is_variant or not _has_revision(raw):
            result.append(event)
            continue
        key = _content(raw)
        if key in kept:
            kept[key] = replace(kept[key], copies=kept[key].copies + 1)
        else:
            kept[key] = event
            result.append(key)
    return [kept[item] if isinstance(item, tuple) else item for item in result]


def _own_number(event: HistoryEvent) -> int:
    return event.raw["history_id"] if event.archived_at else event.row_id


def _first_numbers(
    events: list[HistoryEvent], snapshots: dict[tuple, int]
) -> dict[tuple, int]:
    """每一次操作最早的歷史編號。

    合併或放回條目時現行紀錄可能換編號，封存的紀錄沒有跟著換；兩邊要用換編號之前的比較。
    """
    numbers = dict(snapshots)
    for event in events:
        if not event.is_variant:
            key = _content(event.raw)
            numbers[key] = min(_own_number(event), numbers.get(key, _MAX_ID))
    return numbers


def _order(event: HistoryEvent, numbers: dict[tuple, int]) -> tuple:
    """時間只到秒；同一秒內依寫入當時的歷史編號，可能屬於舊條目的排在最舊。

    保留筆數會越過較新的紀錄留下最近一次審核，所以封存與否不代表先後；
    刪除來源的操作沒有新的修訂序號，也不能用來排序。編號在條目刪除後才會重用。
    """
    number = _own_number(event)
    if not event.is_variant and (event.raw["batch"] or _has_revision(event.raw)):
        number = numbers[_content(event.raw)]  # 沒有批次與序號的舊紀錄認不出是同一筆
    settled = event.view_only not in (_EARLIER, _UNPROVEN)
    return event.raw["at"], settled, number, event.table


def read_events(
    conn: sqlite3.Connection, entry_id: int, *, merge_copies: bool = True
) -> list[HistoryEvent]:
    """條目的所有歷史，新的在前；條目不存在時回傳空清單。"""
    entries = _rows(conn, "SELECT * FROM entry WHERE id=?", (entry_id,))
    if not entries:
        return []
    entry = entries[0]
    ref = EntryRef(entry_id, *(entry[name] for name in IDENTITY), entry["en_us"])
    merged = _merges(conn, ref.identity)
    events = _entry_events(conn, entry, ref, merged)
    numbers = _first_numbers(events, merged.numbers)
    if merge_copies:
        events = _fold(events)
    events += _variant_events(conn, ref, merged)
    return sorted(events, key=lambda e: _order(e, numbers), reverse=True)


def read_page(
    conn: sqlite3.Connection,
    entry_id: int,
    wanted: HistoryFilter,
    *,
    offset: int = 0,
    limit: int = 20,
    merge_copies: bool = True,
) -> HistoryPage:
    """一頁歷史；單一條目的紀錄量有限，先讀完才能正確折疊與篩選。"""
    everything = read_events(conn, entry_id, merge_copies=merge_copies)
    matched = [event for event in everything if wanted.accepts(event)]
    return HistoryPage(
        matched[offset : offset + limit],
        len(matched),
        sum(event.copies for event in everything),
        tuple(sorted({e.source for e in everything if e.source is not None})),
        archive_status(conn),
    )


__all__ = [
    "EntryRef",
    "HistoryEvent",
    "HistoryFilter",
    "HistoryPage",
    "read_events",
    "read_page",
]
