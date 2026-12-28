"""一個條目的完整歷史：現行紀錄、封存紀錄、被合併條目的紀錄，以及其他原文的紀錄（只讀）。

* 封存以條目身分（類型、版本、模組、鍵）查詢，因為條目編號會被重複使用。
* 合併重複條目時，歷史會先複製到保留的條目再刪除原條目；復原合併又會重建。所以同一次操作可能有
  多份內容相同的紀錄。只有帶修訂序號（全庫唯一）且所有欄位相同的才確定是同一次操作，可以折疊；
  折疊只影響顯示，``merge_copies=False`` 會列出每一份原始紀錄。
* 同一個身分可能刪除後重建，清理也可能把較早的那一代放回來。最後一次刪除（或封存中斷）之前封存的
  紀錄，只有內容和目前條目自己的紀錄相同時才確定屬於它。
* 從別的條目併入、屬於已刪除的舊條目、或無法確定屬於哪一代的紀錄，都只能查看。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from translation_tool.translation_db.entry_identity import IDENTITY
from translation_tool.translation_db.history_archive import STATE_ENABLED, ArchiveStatus
from translation_tool.translation_db.history_archive import status as archive_status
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
_FOREVER = "9999"  # 比任何時間字串都大
_VARIANT_ONLY = "其他原文的歷史只提供查看"
_FOREIGN = "這筆紀錄來自被合併的條目，不能證明目前條目的內容"
_EARLIER = "這筆紀錄早於目前條目建立的時間，屬於已刪除的舊條目"
_UNPROVEN = "這筆紀錄封存之後，條目曾被刪除或封存曾中斷，無法排除它屬於已刪除的舊條目"


@dataclass(frozen=True)
class EntryRef:
    """條目編號與身分；編號會被重複使用，兩者都相同才是同一個條目。"""

    entry_id: int
    kind: str
    mc_version: str
    mod_id: str
    key: str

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
class _Merged:
    """合併紀錄中和一個條目有關的部分。"""

    absorbed: dict[tuple[str, ...], str]  # 目前仍併入這個條目的其他身分 -> 合併時間
    foreign: dict[tuple, tuple[str, ...]]  # 其他條目在合併前就有的紀錄 -> 原條目身分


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
    """封存表存在，而且來源表的欄位與封存欄位都在；結構損壞時仍要能看現行歷史。"""

    def columns(name: str) -> set[str]:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({name})")}

    source = columns(table.removesuffix("_archive")) - {"id"}
    needed = {"archive_id", "archived_at", "reason", "history_id", *IDENTITY}
    return bool(source) and needed | source <= columns(table)


def _content(raw: dict[str, Any]) -> tuple:
    return tuple(raw.get(name) for name in _FIELDS)


def _has_revision(raw: dict[str, Any]) -> bool:
    """有修訂序號（全庫唯一）時，內容相同就確定是同一次操作。"""
    return raw.get("new_revision") is not None or raw.get("prev_revision") is not None


def _merges(conn: sqlite3.Connection, identity: tuple[str, ...]) -> _Merged:
    """找出曾和這個條目合併的條目；一次合併之後再被合併的也要往回追。"""
    if not _exists(conn, "duplicate_merge_batch"):
        return _Merged({}, {})
    pending: list[tuple[str, ...]] = [identity]
    absorbed: dict[tuple[str, ...], str] = {}
    foreign: dict[tuple, tuple[str, ...]] = {}
    while pending:
        current = pending.pop()
        key = json.dumps(current[3], ensure_ascii=False)
        found = [
            (group, payload, merged_at[:19].replace("T", " "))
            for text, merged_at in conn.execute(
                "SELECT payload, created_at FROM duplicate_merge_batch "
                "WHERE mc_version=? AND instr(payload, ?) > 0",
                (current[1], key),
            )
            for payload in (json.loads(text),)
            for group in payload["groups"]
            if list(current) in group["identities"]
        ]
        for group, payload, merged_at in found:
            _collect_foreign(payload["snapshots"][group["id"]], identity, foreign)
            if group["id"] in payload.get("restored_groups", ()):
                continue
            survivor = group["entry_ids"].index(group["survivor_id"])
            if tuple(group["identities"][survivor]) != current:
                continue
            for other in map(tuple, group["identities"]):
                if other == identity:
                    continue
                if other not in absorbed:
                    pending.append(other)
                absorbed[other] = max(absorbed.get(other, ""), merged_at)
    return _Merged(absorbed, foreign)


def _collect_foreign(snapshot: dict, identity: tuple, foreign: dict) -> None:
    def rows(table: str) -> list[dict[str, Any]]:
        data = snapshot[table]
        return [dict(zip(data["columns"], row, strict=True)) for row in data["rows"]]

    owners = {row["id"]: tuple(row[name] for name in IDENTITY) for row in rows("entry")}
    for row in rows("history"):
        owner = owners.get(row["entry_id"])
        if owner is not None and owner != identity:
            foreign.setdefault(_content(row), owner)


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
        for owner, until in ((identity, _FOREVER), *merged.absorbed.items()):
            found += [
                ("history_archive", row["archive_id"], row, owner)
                for row in _archived(conn, "history_archive", owner, until)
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
    conn: sqlite3.Connection, table: str, identity: tuple[str, ...], until: str
) -> list[dict[str, Any]]:
    """``until`` 以前封存的紀錄；被併入的身分在合併之後可能又重建成別的條目。"""
    return _rows(
        conn,
        f"SELECT * FROM {table} WHERE kind=? AND mc_version=? AND mod_id=? AND key=? "
        "AND archived_at<=?",
        (*identity, until),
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
        for owner, until in ((identity, _FOREVER), *merged.absorbed.items()):
            found += [
                (
                    "variant_history_archive",
                    row["archive_id"],
                    row,
                    owner if owner != identity else (),
                )
                for row in _archived(conn, "variant_history_archive", owner, until)
            ]
    return [
        HistoryEvent(
            ref,
            table,
            row_id,
            row,
            Evidence(row["source"]),
            _VARIANT_ONLY,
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


def _order(event: HistoryEvent) -> tuple:
    """時間只到秒；同一秒內先封存的較舊，現行紀錄最新，各自依編號。

    刪除來源的操作沒有新的修訂序號，歷史編號會重用，都不能單獨用來排序。
    """
    return event.raw["at"], not event.archived_at, event.row_id


def read_events(
    conn: sqlite3.Connection, entry_id: int, *, merge_copies: bool = True
) -> list[HistoryEvent]:
    """條目的所有歷史，新的在前；條目不存在時回傳空清單。"""
    entries = _rows(conn, "SELECT * FROM entry WHERE id=?", (entry_id,))
    if not entries:
        return []
    entry = entries[0]
    ref = EntryRef(entry_id, *(entry[name] for name in IDENTITY))
    merged = _merges(conn, ref.identity)
    events = _entry_events(conn, entry, ref, merged)
    if merge_copies:
        events = _fold(events)
    events += _variant_events(conn, ref, merged)
    return sorted(events, key=_order, reverse=True)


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
