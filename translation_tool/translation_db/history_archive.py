"""歷史封存：被刪除的 ``history``／``variant_history`` 列，在同一筆交易存進同庫的封存表。

``history`` 每個條目只留最近幾筆（見 ``history_retention``），刪除條目或其他原文也會連帶刪除歷史。
封存由刪除觸發器執行，所有刪除路徑都會經過；封存寫不進去時原本的刪除一起失敗、整筆交易回復。

* 一列封存代表「這列歷史在這個時間被刪除」。原歷史編號會被 SQLite 重複使用，只當參考欄位，
  主鍵是封存自己的 ``archive_id``。
* 每列自帶條目身分（類型、版本、模組、鍵），條目刪除後仍可查。條目與其他原文的 ``BEFORE DELETE``
  觸發器先明確刪除歷史，這時身分還查得到；等外鍵串聯時父列已經不在。
* ``reason`` 是封存原因，與原始操作的 ``action`` 分開；無法確定時記為 ``unknown``。

啟用狀態記在 ``meta.history_archive``。全新資料庫建立時啟用；既有資料庫不自動啟用，由
``tools/history_archive.py`` 備份後啟用。標記與實際結構不一致時，可寫開啟會拒絕，不自動補建：
空的封存表會讓人以為歷史仍然完整。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

META_KEY = "history_archive"
MIN_SCHEMA_VERSION = 20  # 兩張歷史表都存在的最早版本
REASON_FLAG = "history_archive_reason"  # 刪除條目／其他原文期間暫時存在的 meta 旗標
_TX_FLAG = "tx_active"  # 與 change_tracker.TX_ACTIVE 相同：程式自己的寫入交易

REASON_RETENTION = "retention"
REASON_ENTRY = "entry_deleted"
REASON_VARIANT = "variant_deleted"
REASON_UNKNOWN = "unknown"

STATE_NEVER = "never"
STATE_ENABLED = "enabled"
STATE_DISABLED = "disabled"
STATE_BROKEN = "broken"

_IDENTITY = ("kind", "mc_version", "mod_id", "key")
_HEAD = (
    "archive_id INTEGER PRIMARY KEY",
    "archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP",
    "reason TEXT NOT NULL",
    "history_id INTEGER NOT NULL",
    *(f"{name} TEXT" for name in _IDENTITY),
)
# 封存表 -> (來源表, 來源表以外另存的欄位)
_TABLES = {
    "history_archive": ("history", ()),
    "variant_history_archive": (
        "variant_history",
        ("entry_id INTEGER", "variant_en_us TEXT"),
    ),
}
_INDEXES = {
    f"idx_{table}_identity": (
        f"CREATE INDEX idx_{table}_identity ON {table} "
        "(mod_id, key, mc_version, kind, archive_id)"
    )
    for table in _TABLES
}
_REASON = (
    f"COALESCE((SELECT value FROM meta WHERE key='{REASON_FLAG}'), "
    f"CASE WHEN EXISTS (SELECT 1 FROM meta WHERE key='{_TX_FLAG}') "
    f"THEN '{REASON_RETENTION}' ELSE '{REASON_UNKNOWN}' END)"
)


@dataclass(frozen=True)
class ArchiveStatus:
    """封存狀態；``gaps`` 是可能沒有封存到歷史的期間（``from`` 為 ``None`` 表示無法確定）。"""

    state: str
    problem: str = ""
    since: str = ""
    gaps: tuple[dict[str, str | None], ...] = ()


class HistoryArchiveError(ValueError):
    """封存狀態不允許這次操作；訊息可直接顯示給使用者。"""


def _now() -> str:
    return datetime.now(UTC).replace(tzinfo=None).isoformat(" ", "seconds")


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    return {r[1]: r[2] for r in conn.execute(f"PRAGMA table_info({table})")}


def _source_columns(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    """要封存的來源欄位（原編號另存為 ``history_id``）。"""
    return {k: v for k, v in _columns(conn, table).items() if k != "id"}


def _extra_columns(table: str) -> dict[str, str]:
    return dict(item.split() for item in _TABLES[table][1])


def missing_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    """封存表少了哪些欄位：封存專用欄位，以及來源表目前的每個欄位。"""
    want = (
        {item.split()[0] for item in _HEAD}
        | set(_source_columns(conn, _TABLES[table][0]))
        | set(_extra_columns(table))
    )
    return sorted(want - set(_columns(conn, table)))


def _flagged(reason: str, body: str) -> str:
    """在觸發器內刪除歷史，期間以 meta 旗標標明封存原因。"""
    return (
        f"INSERT INTO meta (key, value) VALUES ('{REASON_FLAG}', '{reason}'); "
        f"{body} DELETE FROM meta WHERE key='{REASON_FLAG}';"
    )


def _triggers(conn: sqlite3.Connection) -> dict[str, str]:
    """依來源表目前的欄位產生觸發器。"""
    history = list(_source_columns(conn, "history"))
    variant = list(_source_columns(conn, "variant_history"))
    identity = ", ".join(_IDENTITY)
    entry = ", ".join(f"e.{name}" for name in _IDENTITY)
    return {
        "history_archive_row": (
            "CREATE TRIGGER history_archive_row BEFORE DELETE ON history BEGIN "
            f"INSERT INTO history_archive (reason, history_id, {identity}, "
            f"{', '.join(history)}) SELECT {_REASON}, OLD.id, {entry}, "
            f"{', '.join('OLD.' + c for c in history)} "
            "FROM (SELECT 1) LEFT JOIN entry e ON e.id=OLD.entry_id; END"
        ),
        "variant_history_archive_row": (
            "CREATE TRIGGER variant_history_archive_row "
            "BEFORE DELETE ON variant_history BEGIN "
            f"INSERT INTO variant_history_archive (reason, history_id, {identity}, "
            f"entry_id, variant_en_us, {', '.join(variant)}) "
            f"SELECT {_REASON}, OLD.id, {entry}, v.entry_id, v.en_us, "
            f"{', '.join('OLD.' + c for c in variant)} "
            "FROM (SELECT 1) LEFT JOIN entry_variant v ON v.id=OLD.variant_id "
            "LEFT JOIN entry e ON e.id=v.entry_id; END"
        ),
        "history_archive_entry": (
            "CREATE TRIGGER history_archive_entry BEFORE DELETE ON entry BEGIN "
            + _flagged(
                REASON_ENTRY,
                "DELETE FROM history WHERE entry_id=OLD.id; "
                "DELETE FROM variant_history WHERE variant_id IN "
                "(SELECT id FROM entry_variant WHERE entry_id=OLD.id);",
            )
            + " END"
        ),
        "history_archive_variant": (
            "CREATE TRIGGER history_archive_variant "
            "BEFORE DELETE ON entry_variant BEGIN "
            + _flagged(
                REASON_VARIANT, "DELETE FROM variant_history WHERE variant_id=OLD.id;"
            )
            + " END"
        ),
    }


def _normalized(sql: str | None) -> str:
    return " ".join((sql or "").split())


def _objects(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        name: _normalized(sql)
        for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'trigger') "
            "AND (name LIKE 'history_archive%' OR name LIKE 'variant_history_archive%')"
        )
    }


def _record(conn: sqlite3.Connection) -> dict | None:
    """啟用標記；沒有回傳 ``None``，內容無法解讀回傳空字典。"""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (META_KEY,)).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("state") not in (
        STATE_ENABLED,
        STATE_DISABLED,
    ):
        return {}
    gaps = data.get("gaps") or []
    if not isinstance(gaps, list) or not all(isinstance(gap, dict) for gap in gaps):
        return {}
    return data


def _incomplete_tables(conn: sqlite3.Connection) -> list[str]:
    """封存表缺少的資料表或欄位。"""
    missing = []
    for table in _TABLES:
        if not _columns(conn, table):
            missing.append(f"資料表 {table}")
            continue
        missing += [f"欄位 {table}.{name}" for name in missing_columns(conn, table)]
    return missing


def _lost_head_columns(conn: sqlite3.Connection) -> list[str]:
    """既有封存表缺少的封存專用欄位（時間、原因、身分）；無法從來源表補回。"""
    lost = []
    for table in _TABLES:
        have = _columns(conn, table)
        want = {item.split()[0] for item in _HEAD} | set(_extra_columns(table))
        lost += [f"欄位 {table}.{name}" for name in sorted(want - set(have)) if have]
    return lost


def _broken_triggers(conn: sqlite3.Connection) -> list[str]:
    stored = _objects(conn)
    return [
        name
        for name, sql in _triggers(conn).items()
        if stored.get(name) != _normalized(sql)
    ]


def _problem(conn: sqlite3.Connection, record: dict | None) -> str:
    stored = _objects(conn)
    if record is None:
        return "找到封存結構，但沒有啟用紀錄" if stored else ""
    if not record:
        return "啟用紀錄無法解讀"
    if record["state"] == STATE_DISABLED:
        left = sorted(set(_triggers(conn)) & set(stored))
        return f"紀錄為已停用，但觸發器仍在：{'、'.join(left)}" if left else ""
    missing = _incomplete_tables(conn)
    if missing:
        return f"缺少{'、'.join(missing)}"
    broken = _broken_triggers(conn)
    return f"觸發器遺失或定義不同：{'、'.join(broken)}" if broken else ""


def status(conn: sqlite3.Connection) -> ArchiveStatus:
    """目前狀態；只讀取，不修復。"""
    if not _columns(conn, "variant_history"):
        return ArchiveStatus(STATE_NEVER)  # 唯讀開啟的舊版資料庫
    record = _record(conn)
    problem = _problem(conn, record)
    state = record["state"] if record else STATE_NEVER
    return ArchiveStatus(
        state=STATE_BROKEN if problem else state,
        problem=problem,
        since=str((record or {}).get("since") or ""),
        gaps=tuple((record or {}).get("gaps") or ()),
    )


def fingerprint(conn: sqlite3.Connection) -> tuple[int, str | None]:
    """（結構版本, 啟用紀錄原文）：兩者都沒變時，:func:`status` 的結果也不會變。"""
    cookie = conn.execute("PRAGMA main.schema_version").fetchone()[0]
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone()
    row = (
        has_meta
        and conn.execute("SELECT value FROM meta WHERE key=?", (META_KEY,)).fetchone()
    )
    return cookie, row[0] if row else None


def refusal(conn: sqlite3.Connection) -> str:
    """不能寫入的原因；可以寫入時回傳空字串。"""
    problem = status(conn).problem
    if not problem:
        return ""
    return (
        f"歷史封存異常（{problem}），為避免遺失歷史已停止寫入，仍可唯讀開啟。"
        "請先備份，再用 tools/history_archive.py 檢查與修復"
    )


def _create_tables(conn: sqlite3.Connection) -> None:
    """建立封存表與索引；已存在的表補上來源表後來新增的欄位。"""
    for table, (source, extra) in _TABLES.items():
        columns = _source_columns(conn, source)
        have = _columns(conn, table)
        if not have:
            body = ", ".join(
                (*_HEAD, *extra, *(f"{name} {kind}" for name, kind in columns.items()))
            )
            conn.execute(f"CREATE TABLE {table} ({body})")
        else:
            for name, kind in columns.items():
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    present = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    for name, sql in _INDEXES.items():
        if name not in present:
            conn.execute(sql)


def _drop_triggers(conn: sqlite3.Connection) -> None:
    for name in _triggers(conn):
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")


def suspend(conn: sqlite3.Connection) -> None:
    """升級要重建 ``history``／``variant_history`` 時先移除觸發器，否則 SQLite 不允許改名。

    只能在升級交易內呼叫，升級完成後由 :func:`follow_schema` 裝回；期間不可刪除歷史。
    """
    _drop_triggers(conn)


def _install_triggers(conn: sqlite3.Connection) -> None:
    _drop_triggers(conn)
    for sql in _triggers(conn).values():
        conn.execute(sql)


def _write_record(conn: sqlite3.Connection, record: dict) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (META_KEY, json.dumps(record, ensure_ascii=False)),
    )


def install_new(conn: sqlite3.Connection) -> None:
    """全新資料庫：在呼叫端的交易內建立並啟用。"""
    _create_tables(conn)
    _install_triggers(conn)
    _write_record(conn, {"state": STATE_ENABLED, "since": _now(), "gaps": []})


def follow_schema(conn: sqlite3.Connection) -> None:
    """升級改動 ``history`` 或 ``variant_history`` 的欄位後，在同一筆交易讓封存跟上。

    只處理啟用中且封存表仍在的資料庫；其他狀態留給開啟時的檢查回報。
    """
    record = _record(conn)
    if not record or record["state"] != STATE_ENABLED:
        return
    if all(_columns(conn, table) for table in _TABLES):
        _create_tables(conn)
        _install_triggers(conn)


def enable(conn: sqlite3.Connection) -> str:
    """啟用或修復（在呼叫端的寫入交易內）；回傳做了什麼的說明。

    封存表遺失或缺欄位時不補建，只能從備份還原，或先停用、接受缺口後重新啟用。
    """
    record = _record(conn)
    problem = _problem(conn, record)
    state = record["state"] if record else STATE_NEVER
    if state == STATE_ENABLED and not problem:
        return "歷史封存已經啟用，沒有變更"
    # 從未啟用時沒有封存表是正常的；其他情況代表先前的封存內容不見了
    missing = _incomplete_tables(conn) if record is not None or problem else []
    if missing and state != STATE_DISABLED:
        raise HistoryArchiveError(
            f"缺少{'、'.join(missing)}，封存內容可能已遺失，不能直接修復。"
            "請從備份還原；確定放棄遺失的部分時，先停用再重新啟用"
        )
    lost = _lost_head_columns(conn)
    if lost:
        raise HistoryArchiveError(
            f"封存表缺少{'、'.join(lost)}，這些欄位無法補建，只能從備份還原"
        )
    now = _now()
    record = record or {}
    gaps = list(record.get("gaps") or [])
    if missing:
        gaps.append(
            {
                "from": record.get("since") or None,
                "to": now,
                "reason": f"缺少{'、'.join(missing)}，先前封存的內容已遺失",
            }
        )
    if state == STATE_DISABLED:
        gaps.append(
            {"from": record.get("disabled_at"), "to": now, "reason": "停用期間"}
        )
    elif problem:
        gaps.append({"from": None, "to": now, "reason": problem})
    _create_tables(conn)
    _install_triggers(conn)
    _write_record(
        conn,
        {"state": STATE_ENABLED, "since": record.get("since") or now, "gaps": gaps},
    )
    left = refusal(conn)
    if left:
        raise HistoryArchiveError(left)
    return f"已修復：{problem}" if problem else "已啟用歷史封存"


def disable(conn: sqlite3.Connection) -> str:
    """停用（在呼叫端的寫入交易內）：移除觸發器，保留已封存的內容。"""
    record = _record(conn)
    stored = _objects(conn)
    if record is None and not stored:
        return "歷史封存尚未啟用，沒有變更"
    if record and record["state"] == STATE_DISABLED and not _problem(conn, record):
        return "歷史封存已經停用，沒有變更"
    record = record or {}
    _drop_triggers(conn)
    _write_record(
        conn,
        {
            "state": STATE_DISABLED,
            "since": record.get("since") or "",
            "disabled_at": _now(),
            "gaps": list(record.get("gaps") or []),
        },
    )
    return "已停用歷史封存；已封存的內容保留，之後刪除的歷史不再封存"


__all__ = [
    "META_KEY",
    "MIN_SCHEMA_VERSION",
    "STATE_BROKEN",
    "STATE_DISABLED",
    "STATE_ENABLED",
    "STATE_NEVER",
    "ArchiveStatus",
    "HistoryArchiveError",
    "disable",
    "enable",
    "fingerprint",
    "follow_schema",
    "install_new",
    "refusal",
    "status",
    "suspend",
]
