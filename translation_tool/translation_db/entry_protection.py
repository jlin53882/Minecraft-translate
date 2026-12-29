"""資料庫內的保護清單：清單、應維持的內容與檢查規則都存在同一個資料庫檔案。

``protected_entry`` 記錄每個條目的身分、原文與啟用當時生效的譯文（含來源與審核狀態），
``protected_variant`` 記錄這些條目的其他原文。永久觸發器擋下會改到清單條目的寫入，所以直接用 SQL
或同結構版本的舊程式寫入時也有效。清單只能由 ``tools/protection.py`` 建立、更新與停用。

* 啟用紀錄在 ``meta.entry_protection``；``version`` 每次變更都換新，已開啟的連線靠它發現清單換過。
* 可寫開啟時完整核對（:func:`refusal`）；任何不符都拒絕寫入，不自動修復。
* 沒有啟用時沿用資料庫旁的清單檔（見 ``protected_entries``）。

這能防止誤寫，不能防止有人刻意移除觸發器或替換資料表。升級若要重建有觸發器的資料表，必須在同一筆
交易內重新安裝（:func:`reinstall_triggers`），否則下次開啟會視為異常。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from translation_tool.translation_db.protected_rules import (
    BLOCKED,
    EFFECTIVE_BLOCKED,
    LIST_LOCKED,
    PRIORITY_BLOCKED,
    RULES,
    SOURCE_BLOCKED,
)
from translation_tool.translation_db.schema import (
    BUILTIN_SOURCE_NAMES,
    CUSTOM_SOURCE_BASE,
    SRC_AI_REPAIR,
    SRC_MANUAL,
)

META_KEY = "entry_protection"
MIN_SCHEMA_VERSION = 20

STATE_NEVER = "never"
STATE_ENABLED = "enabled"
STATE_DISABLED = "disabled"
STATE_BROKEN = "broken"

CONTENT_EFFECTIVE = "effective"  # 有生效譯文
CONTENT_BLANK = "blank"  # 有譯文列，但全部是空字串
CONTENT_NONE = "none"  # 沒有任何譯文列

_ENTRY_COLUMNS = (
    "entry_id INTEGER PRIMARY KEY",
    "kind TEXT NOT NULL",
    "mc_version TEXT NOT NULL",
    "mod_id TEXT NOT NULL",
    "key TEXT NOT NULL",
    "en_us TEXT NOT NULL",
    "content TEXT NOT NULL",
    "zh_tw TEXT",
    "source INTEGER",
    "source_name TEXT",
    "review_status TEXT",
)
_VARIANT_COLUMNS = (
    "variant_id INTEGER PRIMARY KEY",
    "entry_id INTEGER NOT NULL",
    "en_us TEXT NOT NULL",
    "content TEXT NOT NULL",
    "zh_tw TEXT",
    "source INTEGER",
    "source_name TEXT",
    "review_status TEXT",
)
_LOG_COLUMNS = (
    "id INTEGER PRIMARY KEY",
    "at TEXT NOT NULL",
    "action TEXT NOT NULL",
    "reason TEXT NOT NULL",
    "count_before INTEGER NOT NULL",
    "count_after INTEGER NOT NULL",
    "added INTEGER NOT NULL",
    "removed INTEGER NOT NULL",
    "changed INTEGER NOT NULL",
    "digest_before TEXT NOT NULL",
    "digest_after TEXT NOT NULL",
    "version TEXT NOT NULL",
)
_TABLES = {
    "protected_entry": (
        *_ENTRY_COLUMNS,
        "UNIQUE (kind, mc_version, mod_id, key)",
    ),
    "protected_variant": _VARIANT_COLUMNS,
    "protected_entry_log": _LOG_COLUMNS,
}
_LIST_TABLES = ("protected_entry", "protected_variant")

# 與 ``TranslationDB._priority_parts`` 的審核分組相同
_REVIEW_GROUP = (
    "CASE WHEN t.review_status='reviewed' THEN 0 "
    "WHEN t.checker <> '' AND t.review_status IS NOT 'unreviewed' THEN 0 ELSE 1 END"
)


@dataclass(frozen=True)
class ProtectionStatus:
    """保護狀態；``count``、``digest`` 是啟用紀錄的值。

    異常時另外提供目前清單實際的筆數與摘要；清單讀不到時為 ``None``。
    """

    state: str
    problem: str = ""
    count: int = 0
    digest: str = ""
    version: str = ""
    since: str = ""
    actual_count: int | None = None
    actual_digest: str | None = None


@dataclass(frozen=True)
class ProtectionPreview:
    """清單變更前的核對結果；``token`` 代表這次看到的內容，套用前必須仍然相同。"""

    count_before: int
    count_after: int
    added: tuple[int, ...] = ()
    removed: tuple[int, ...] = ()
    changed: tuple[int, ...] = ()  # 仍在清單，但內容與清單記錄的不同
    missing: tuple[int, ...] = ()  # 資料庫沒有這個編號
    unverified: bool = False  # 原本的清單不完整，無法逐筆比對內容
    contents: dict[str, int] = field(default_factory=dict)
    digest_before: str = ""
    digest_after: str = ""
    token: str = ""


class ProtectionError(ValueError):
    """保護狀態不允許這次操作；訊息可直接顯示給使用者。"""


def _now() -> str:
    return datetime.now(UTC).replace(tzinfo=None).isoformat(" ", "seconds")


# ---------------------------------------------------------------- 觸發器
def _position(value: str, source: str) -> str:
    """來源在逗號清單 ``value`` 裡的位置；沒列出回傳 NULL。"""
    return f"NULLIF(instr(','||{value}||',', ','||{source}||','), 0)"


def _rank(value: str) -> str:
    """與 ``schema.rank_sql`` 相同的排序，但優先序來自 SQL 運算式 ``value``。

    沒列出的來源排在最後、依代碼排序；AI 修復沒列出時緊接在人工之後（人工也沒列出時排最前）。
    """
    return (
        f"COALESCE({_position(value, 't.source')}, "
        f"CASE WHEN t.source={SRC_AI_REPAIR} "
        f"THEN COALESCE({_position(value, str(SRC_MANUAL))}, 0)+0.5 END, "
        "1000000+t.source)"
    )


def _choice(value: str, table: str, owner: str, owner_id: str) -> str:
    """依優先序 ``value`` 選出的生效來源代碼。"""
    return (
        f"(SELECT t.source FROM {table} t WHERE t.{owner}={owner_id} AND t.zh_tw<>'' "
        f"ORDER BY {_REVIEW_GROUP}, {_rank(value)} LIMIT 1)"
    )


def _priority_conflict(value: str) -> str:
    """依優先序 ``value`` 會換掉清單內容的條目編號（同一來源的內容另由規則保護）。"""
    return (
        "SELECT p.entry_id FROM protected_entry p WHERE p.source IS NOT "
        f"{_choice(value, 'translation', 'entry_id', 'p.entry_id')} "
        "UNION ALL SELECT p.entry_id FROM protected_variant p WHERE p.source IS NOT "
        f"{_choice(value, 'variant_translation', 'variant_id', 'p.variant_id')}"
    )


def _source_conflict(value: str) -> str:
    """自訂來源登錄 ``value`` 和清單記錄的來源名稱對不上。"""
    named = " UNION ".join(
        f"SELECT source, source_name FROM {table} "
        f"WHERE source>={CUSTOM_SOURCE_BASE} AND source_name IS NOT NULL"
        for table in _LIST_TABLES
    )
    return (
        f"SELECT 1 FROM ({named}) p WHERE p.source IS NOT "
        f"(SELECT j.value FROM json_each({value}) j WHERE j.key=p.source_name)"
    )


def _trigger(name: str, event: str, when: str, mark: str) -> str:
    clause = f" WHEN {when}" if when else ""
    return f"CREATE TRIGGER {name} {event}{clause} BEGIN SELECT RAISE(ABORT, '{mark}'); END"


def _rule_triggers() -> dict[str, str]:
    """寫入清單條目的檢查；條目的 REPLACE 會先刪除舊列，所以新增時也要檢查。"""
    result = {}
    for number, (table, event, changed, entry) in enumerate(RULES):
        name = f"protected_rule_{number}"
        result[name] = _trigger(
            name,
            f"{event} ON {table}",
            f"{changed} AND EXISTS "
            f"(SELECT 1 FROM protected_entry WHERE entry_id={entry})".replace(
                "main.", ""
            ),
            BLOCKED,
        )
    result |= _replace_triggers()
    result["protected_entry_replaced"] = _trigger(
        "protected_entry_replaced",
        "AFTER INSERT ON entry",
        "EXISTS (SELECT 1 FROM protected_entry WHERE entry_id=NEW.id) "
        "OR EXISTS (SELECT 1 FROM protected_entry WHERE kind=NEW.kind "
        "AND mc_version=NEW.mc_version AND mod_id=NEW.mod_id AND key=NEW.key)",
        BLOCKED,
    )
    return result


def _replace_triggers() -> dict[str, str]:
    """``OR REPLACE`` 會移走編號或身分相同的舊列，而且預設不觸發刪除檢查；在取代之前擋下。"""
    owners = {
        "translation": "r.entry_id",
        "entry_variant": "r.entry_id",
        "variant_translation": (
            "(SELECT entry_id FROM entry_variant WHERE id=r.variant_id)"
        ),
    }
    result = {}
    for table, owner in owners.items():
        taken = (
            f"EXISTS (SELECT 1 FROM {table} r JOIN protected_entry p "
            f"ON p.entry_id={owner} WHERE r.id=NEW.id)"
        )
        for event, when in (
            ("INSERT", taken),
            ("UPDATE", f"NEW.id IS NOT OLD.id AND {taken}"),
        ):
            name = f"protected_{table}_replaced_{event.lower()}"
            result[name] = _trigger(name, f"BEFORE {event} ON {table}", when, BLOCKED)
    result["protected_entry_replaced_update"] = _trigger(
        "protected_entry_replaced_update",
        "BEFORE UPDATE ON entry",
        "(NEW.id IS NOT OLD.id OR NEW.kind IS NOT OLD.kind "
        "OR NEW.mc_version IS NOT OLD.mc_version OR NEW.mod_id IS NOT OLD.mod_id "
        "OR NEW.key IS NOT OLD.key) "
        "AND (EXISTS (SELECT 1 FROM protected_entry WHERE entry_id=NEW.id) "
        "OR EXISTS (SELECT 1 FROM protected_entry WHERE kind=NEW.kind "
        "AND mc_version=NEW.mc_version AND mod_id=NEW.mod_id AND key=NEW.key))",
        BLOCKED,
    )
    return result


def _derived_triggers() -> dict[str, str]:
    """生效譯文、來源優先序與自訂來源登錄的檢查。"""
    result = {}
    for event in ("INSERT", "UPDATE"):
        name = f"protected_effective_{event.lower()}"
        result[name] = _trigger(
            name,
            f"AFTER {event} ON effective",
            "EXISTS (SELECT 1 FROM protected_entry p WHERE p.entry_id=NEW.entry_id "
            "AND (p.zh_tw IS NOT NEW.zh_tw OR p.source IS NOT NEW.source "
            "OR p.review_status IS NOT NEW.review_status))",
            EFFECTIVE_BLOCKED,
        )
        name = f"protected_priority_{event.lower()}"
        result[name] = _trigger(
            name,
            f"AFTER {event} ON meta",
            "NEW.key='priority' AND (NEW.value='' OR NEW.value GLOB '*[^0-9,]*' "
            f"OR EXISTS ({_priority_conflict('NEW.value')}))",
            PRIORITY_BLOCKED,
        )
        name = f"protected_source_{event.lower()}"
        result[name] = _trigger(
            name,
            f"AFTER {event} ON meta",
            f"NEW.key='custom_sources' AND EXISTS ({_source_conflict('NEW.value')})",
            SOURCE_BLOCKED,
        )
    return result


def _guard_triggers() -> dict[str, str]:
    """清單本身、啟用紀錄與設定列不可被一般清理或直接改寫移除。"""
    result = {}
    for table in _LIST_TABLES:
        for event in ("INSERT", "UPDATE", "DELETE"):
            name = f"{table}_locked_{event.lower()}"
            result[name] = _trigger(name, f"BEFORE {event} ON {table}", "", LIST_LOCKED)
    for event in ("UPDATE", "DELETE"):
        name = f"protected_entry_log_locked_{event.lower()}"
        result[name] = _trigger(
            name, f"BEFORE {event} ON protected_entry_log", "", LIST_LOCKED
        )
    result["protected_meta_insert"] = _trigger(
        "protected_meta_insert",
        "BEFORE INSERT ON meta",
        f"NEW.key='{META_KEY}'",
        LIST_LOCKED,
    )
    result["protected_meta_update"] = _trigger(
        "protected_meta_update",
        "BEFORE UPDATE ON meta",
        f"OLD.key='{META_KEY}' OR (OLD.key IS NOT NEW.key "
        "AND OLD.key IN ('priority', 'custom_sources'))",
        LIST_LOCKED,
    )
    result["protected_meta_delete"] = _trigger(
        "protected_meta_delete",
        "BEFORE DELETE ON meta",
        f"OLD.key IN ('{META_KEY}', 'priority') OR (OLD.key='custom_sources' "
        f"AND EXISTS ({_source_conflict(chr(39) + '{}' + chr(39))}))",
        LIST_LOCKED,
    )
    return result


def _triggers() -> dict[str, str]:
    return {**_rule_triggers(), **_derived_triggers(), **_guard_triggers()}


def _drop_triggers(conn: sqlite3.Connection) -> None:
    for name in _triggers():
        conn.execute(f"DROP TRIGGER IF EXISTS main.{name}")


def reinstall_triggers(conn: sqlite3.Connection) -> None:
    """升級重建資料表後，在同一筆交易裝回觸發器；沒有啟用就不做事。"""
    record = _record(conn)
    if record and record["state"] == STATE_ENABLED:
        _drop_triggers(conn)
        for sql in _triggers().values():
            conn.execute(sql)


# ---------------------------------------------------------------- 狀態
def _normalized(sql: str | None) -> str:
    return " ".join((sql or "").split())


def _table_sql(name: str) -> str:
    return f"CREATE TABLE {name} ({', '.join(_TABLES[name])})"


def _objects(conn: sqlite3.Connection) -> dict[str, str]:
    names = {*_TABLES, *_triggers()}
    return {
        name: _normalized(sql)
        for name, sql in conn.execute(
            "SELECT name, sql FROM main.sqlite_master WHERE type IN ('table', 'trigger')"
        )
        if name in names
    }


def marker(conn: sqlite3.Connection) -> str | None:
    """啟用紀錄原文；清單每次變更都會不同。"""
    if not conn.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='meta'"
    ).fetchone():
        return None
    row = conn.execute(
        "SELECT value FROM main.meta WHERE key=?", (META_KEY,)
    ).fetchone()
    return row[0] if row else None


def _record(conn: sqlite3.Connection) -> dict | None:
    """啟用紀錄；沒有回傳 ``None``，內容無法解讀回傳空字典。"""
    raw = marker(conn)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    kinds = {"state": str, "version": str, "since": str, "count": int, "digest": str}
    if not isinstance(data, dict) or any(
        not isinstance(data.get(name), kind) for name, kind in kinds.items()
    ):
        return {}
    return data if data["state"] in (STATE_ENABLED, STATE_DISABLED) else {}


def _structure_problem(conn: sqlite3.Connection, record: dict | None) -> str:
    """只看結構：紀錄、資料表與觸發器是否一致。"""
    stored = _objects(conn)
    triggers = _triggers()
    if record is None:
        return "找到保護清單，但沒有啟用紀錄" if stored else ""
    if not record:
        return "啟用紀錄無法解讀"
    if record["state"] == STATE_DISABLED:
        left = [name for name in triggers if name in stored]
        return f"紀錄為已停用，但觸發器仍在：{'、'.join(left)}" if left else ""
    wrong = [n for n in _TABLES if stored.get(n) != _normalized(_table_sql(n))]
    if wrong:
        return f"資料表遺失或欄位不同：{'、'.join(wrong)}"
    broken = [n for n, sql in triggers.items() if stored.get(n) != _normalized(sql)]
    return f"觸發器遺失或定義不同：{'、'.join(broken)}" if broken else ""


def _digest(conn: sqlite3.Connection, tables: Iterable[str] = _LIST_TABLES) -> str:
    """清單全部欄位的雜湊；``NULL`` 與空字串不同。"""
    result = hashlib.sha256()
    for table in tables:
        cursor = conn.execute(f"SELECT * FROM {table} ORDER BY 1")
        while rows := cursor.fetchmany(1000):
            result.update(json.dumps(rows, separators=(",", ":")).encode())
        result.update(b"\n")
    return result.hexdigest()


def _content_problem(conn: sqlite3.Connection, record: dict) -> str:
    """清單筆數、雜湊、條目身分與生效內容是否都和紀錄相同。"""
    count = entry_count(conn)
    if count != record["count"]:
        return f"清單筆數不符（紀錄 {record['count']}，實際 {count}）"
    if _digest(conn, (f"main.{t}" for t in _LIST_TABLES)) != record["digest"]:
        return "清單內容和紀錄的雜湊不符"
    different = _changed_entries(conn, limit=1)
    if different:
        return f"條目 {different[0]} 的身分或生效內容和清單記錄的不同"
    problem = _priority_problem(conn)
    if problem:
        return problem
    names = conn.execute(
        "SELECT value FROM main.meta WHERE key='custom_sources'"
    ).fetchone()
    try:
        renamed = conn.execute(
            _source_conflict("?1") + " LIMIT 1", (names[0] if names else "{}",)
        ).fetchone()
    except sqlite3.OperationalError:  # 登錄不是合法的 JSON
        renamed = (1,)
    return "自訂來源的名稱與代碼和清單記錄的不同" if renamed else ""


def _priority_problem(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM main.meta WHERE key='priority'").fetchone()
    valid = row is not None and _valid_priority(row[0])
    return "" if valid else "來源優先序的紀錄遺失或無法解讀"


def _valid_priority(value: str) -> bool:
    return bool(value) and all(
        part.isascii() and part.isdigit() for part in value.split(",")
    )


def status(conn: sqlite3.Connection, *, contents: bool = True) -> ProtectionStatus:
    """目前狀態；只讀取。``contents=False`` 只看紀錄與結構，不核對清單內容。"""
    record = _record(conn)
    problem = _structure_problem(conn, record)
    if not problem and contents and record and record["state"] == STATE_ENABLED:
        problem = _content_problem(conn, record)
    known = record or {}
    actual_count = actual_digest = None
    if problem and contents:
        try:
            actual_count = entry_count(conn)
            actual_digest = _digest(conn, (f"main.{t}" for t in _LIST_TABLES))
        except sqlite3.Error:  # 清單的資料表遺失或損壞
            actual_count = actual_digest = None
    return ProtectionStatus(
        state=STATE_BROKEN if problem else known.get("state", STATE_NEVER),
        problem=problem,
        count=known.get("count", 0),
        digest=known.get("digest", ""),
        version=known.get("version", ""),
        since=known.get("since", ""),
        actual_count=actual_count,
        actual_digest=actual_digest,
    )


def refusal(conn: sqlite3.Connection, *, contents: bool = True) -> str:
    """不能寫入的原因；可以寫入時回傳空字串。"""
    return _refusal_text(status(conn, contents=contents).problem)


def quick_refusal(conn: sqlite3.Connection) -> str:
    """不核對清單內容就能知道的拒絕原因：結構，以及啟用保護後必須有效的來源優先序。"""
    problem = status(conn, contents=False).problem
    if not problem and is_enabled(conn):
        problem = _priority_problem(conn)
    return _refusal_text(problem)


def _refusal_text(problem: str) -> str:
    if not problem:
        return ""
    return (
        f"保護清單異常（{problem}），為避免改到受保護的條目已停止寫入，仍可唯讀開啟。"
        "請先備份，再用 tools/protection.py 檢查與修復"
    )


def is_enabled(conn: sqlite3.Connection) -> bool:
    record = _record(conn)
    return bool(record) and record["state"] == STATE_ENABLED


def entry_ids(conn: sqlite3.Connection) -> set[int]:
    return {r[0] for r in conn.execute("SELECT entry_id FROM main.protected_entry")}


def contains(conn: sqlite3.Connection, entry_id: int) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM main.protected_entry WHERE entry_id=?", (entry_id,)
        ).fetchone()
    )


def entry_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM main.protected_entry").fetchone()[0]


def priority_conflict(conn: sqlite3.Connection, value: str) -> int | None:
    """來源優先序改成 ``value`` 會換掉哪個清單條目的內容；都不會就回傳 ``None``。"""
    row = conn.execute(_priority_conflict("?1") + " LIMIT 1", (value,)).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------- 變更
def _content_sql(table: str, owner: str, owner_id: str, source: str) -> str:
    return (
        f"CASE WHEN {source} IS NOT NULL THEN '{CONTENT_EFFECTIVE}' "
        f"WHEN EXISTS (SELECT 1 FROM {table} x WHERE x.{owner}={owner_id}) "
        f"THEN '{CONTENT_BLANK}' ELSE '{CONTENT_NONE}' END"
    )


_ENTRY_SNAPSHOT = (
    "SELECT e.id, e.kind, e.mc_version, e.mod_id, e.key, e.en_us, "
    + _content_sql("main.translation", "entry_id", "e.id", "f.source")
    + ", f.zh_tw, f.source, source_label(f.source), f.review_status "
    "FROM {ids} w JOIN main.entry e ON e.id=w.entry_id "
    "LEFT JOIN main.effective f ON f.entry_id=e.id"
)
# 其他原文沒有生效譯文表，依目前的優先序選出
_VARIANT_SNAPSHOT = (
    "SELECT v.id, v.entry_id, v.en_us, "
    + _content_sql("main.variant_translation", "variant_id", "v.id", "c.source")
    + ", c.zh_tw, c.source, source_label(c.source), c.review_status "
    "FROM {ids} w JOIN main.entry_variant v ON v.entry_id=w.entry_id "
    "LEFT JOIN main.variant_translation c ON c.variant_id=v.id AND c.source="
    + _choice(
        "(SELECT value FROM main.meta WHERE key='priority')",
        "main.variant_translation",
        "variant_id",
        "v.id",
    )
)


def _register_label(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT value FROM main.meta WHERE key='custom_sources'"
    ).fetchone()
    try:
        names = {int(code): str(name) for name, code in json.loads(row[0]).items()}
    except (TypeError, ValueError, AttributeError):
        names = {}
    names.update(BUILTIN_SOURCE_NAMES)
    conn.create_function("source_label", 1, names.get, deterministic=True)


def _changed_entries(conn: sqlite3.Connection, limit: int = -1) -> list[int]:
    """現在的內容和清單記錄不同的條目；遺失的條目也算。"""
    _register_label(conn)
    entries = _ENTRY_SNAPSHOT.format(ids="main.protected_entry")
    variants = _VARIANT_SNAPSHOT.format(ids="main.protected_entry")
    return [
        row[0]
        for row in conn.execute(
            f"SELECT entry_id FROM (SELECT * FROM main.protected_entry EXCEPT {entries}) "
            "UNION SELECT entry_id FROM "
            f"(SELECT * FROM main.protected_variant EXCEPT {variants}) "
            "UNION SELECT v.entry_id FROM main.entry_variant v "
            "JOIN main.protected_entry p ON p.entry_id=v.entry_id WHERE v.id NOT IN "
            "(SELECT variant_id FROM main.protected_variant) LIMIT ?",
            (limit,),
        )
    ]


def _recorded(conn: sqlite3.Connection) -> tuple[set[int], bool]:
    """清單目前記錄的編號，以及欄位是否完整到可以逐筆比對。"""
    stored = _objects(conn)
    usable = all(
        stored.get(name) == _normalized(_table_sql(name)) for name in _LIST_TABLES
    )
    return (entry_ids(conn) if usable else set()), usable


def _recorded_digest(conn: sqlite3.Connection) -> str:
    """清單應有的雜湊：以啟用紀錄為準，紀錄遺失或已停用時取變更紀錄裡最後一份清單。"""
    digest = (_record(conn) or {}).get("digest")
    if digest or "protected_entry_log" not in _objects(conn):
        return digest or ""
    row = conn.execute(
        "SELECT digest_after FROM main.protected_entry_log "
        "WHERE digest_after<>'' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row[0] if row else ""


def preview(conn: sqlite3.Connection, ids: Iterable[int] | None) -> ProtectionPreview:
    """比對要保護的編號與目前狀態；``ids=None`` 表示沿用清單內的編號。只用到暫存表。

    整份結果都讀同一個時間點的資料；已經在寫入交易內時沿用該交易。
    """
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN")
    try:
        return _preview(conn, ids)
    finally:
        if started:
            conn.rollback()


def _preview(conn: sqlite3.Connection, ids: Iterable[int] | None) -> ProtectionPreview:
    before, usable = _recorded(conn)
    expected = _recorded_digest(conn)
    intact = usable and (
        not expected or _digest(conn, (f"main.{t}" for t in _LIST_TABLES)) == expected
    )
    if ids is None:
        if not before or not intact:
            raise ProtectionError(
                "資料庫內沒有完整的清單可以沿用，請用 --list 指定完整的清單檔"
            )
        ids = before
    wanted = set(ids)
    if not wanted:
        raise ProtectionError("清單是空的；要取消保護請使用 disable")
    _register_label(conn)
    conn.execute("DROP TABLE IF EXISTS temp.wanted_entry")
    conn.execute("CREATE TEMP TABLE wanted_entry (entry_id INTEGER PRIMARY KEY)")
    conn.executemany("INSERT INTO temp.wanted_entry VALUES (?)", ((i,) for i in wanted))
    for table, sql in zip(
        _LIST_TABLES, (_ENTRY_SNAPSHOT, _VARIANT_SNAPSHOT), strict=True
    ):
        conn.execute(f"DROP TABLE IF EXISTS temp.new_{table}")
        columns = [c.split()[0] for c in _TABLES[table] if not c.startswith("UNIQUE")]
        conn.execute(
            f"CREATE TEMP TABLE new_{table} ({', '.join(columns)}, "
            f"PRIMARY KEY ({columns[0]}))"
        )
        conn.execute(
            f"INSERT INTO temp.new_{table} {sql.format(ids='temp.wanted_entry')}"
        )
    found = {
        r[0] for r in conn.execute("SELECT entry_id FROM temp.new_protected_entry")
    }
    kept = before & wanted
    changed = kept & set(_changed_entries(conn)) if kept else set()
    after = _digest(conn, (f"temp.new_{t}" for t in _LIST_TABLES))
    record = _record(conn) or {}
    had_list = bool(expected) or marker(conn) is not None
    unverified = had_list and not intact and after != expected
    raw = json.dumps(
        [
            marker(conn),
            after,
            sorted(before),
            sorted(wanted - found),
            sorted(changed),
            unverified,
        ]
    )
    return ProtectionPreview(
        count_before=len(before),
        count_after=len(wanted),
        added=tuple(sorted(wanted - before)),
        removed=tuple(sorted(before - wanted)),
        changed=tuple(sorted(changed)),
        missing=tuple(sorted(wanted - found)),
        unverified=unverified,
        contents=dict(
            conn.execute(
                "SELECT content, COUNT(*) FROM temp.new_protected_entry GROUP BY content"
            )
        ),
        digest_before=record.get("digest", ""),
        digest_after=after,
        token=hashlib.sha256(raw.encode()).hexdigest()[:12],
    )


def _write_log(
    conn: sqlite3.Connection,
    action: str,
    reason: str,
    plan: ProtectionPreview,
    version: str,
) -> None:
    columns = [c.split()[0] for c in _LOG_COLUMNS[1:]]
    conn.execute(
        f"INSERT INTO main.protected_entry_log ({', '.join(columns)}) "
        f"VALUES ({','.join('?' * len(columns))})",
        (
            _now(),
            action,
            reason,
            plan.count_before,
            plan.count_after,
            len(plan.added),
            len(plan.removed),
            len(plan.changed),
            plan.digest_before,
            plan.digest_after,
            version,
        ),
    )


def _write_record(conn: sqlite3.Connection, record: dict) -> None:
    conn.execute(
        "INSERT INTO main.meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (META_KEY, json.dumps(record)),
    )


def _ensure_log(conn: sqlite3.Connection) -> None:
    """變更紀錄表；結構不同（損壞）時保留舊表並改名，不刪除。"""
    stored = _objects(conn).get("protected_entry_log")
    want = _table_sql("protected_entry_log")
    if stored is not None and stored != _normalized(want):
        suffix = uuid.uuid4().hex[:8]
        conn.execute(
            f"ALTER TABLE protected_entry_log RENAME TO protected_entry_log_{suffix}"
        )
        stored = None
    if stored is None:
        conn.execute(want)


def apply(
    conn: sqlite3.Connection,
    action: str,
    ids: Iterable[int] | None,
    *,
    reason: str,
    token: str,
    accept_changed: bool = False,
) -> ProtectionPreview:
    """啟用或更新清單（在呼叫端已取得寫鎖的交易內）；預覽後資料有變就停止。"""
    if not reason.strip():
        raise ProtectionError("請填寫變更原因")
    plan = preview(conn, ids)
    if plan.token != token:
        raise ProtectionError("預覽之後資料或清單已經改變，請重新預覽再確認")
    if plan.missing:
        shown = "、".join(map(str, plan.missing[:10]))
        raise ProtectionError(f"資料庫沒有 {len(plan.missing)} 個編號：{shown}")
    if plan.changed and not accept_changed:
        raise ProtectionError(
            f"{len(plan.changed)} 筆條目的內容和清單記錄的不同；"
            "請先確認要以目前內容為準，或從備份還原"
        )
    if plan.unverified and not accept_changed:
        raise ProtectionError(
            "資料庫內原本的清單已經不完整，無法確認這些條目是否被改過；"
            "請先確認要以目前內容為準，或從備份還原"
        )
    since = (_record(conn) or {}).get("since") or _now()
    _drop_triggers(conn)
    _ensure_log(conn)
    for table in _LIST_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS main.{table}")
        conn.execute(_table_sql(table))
        conn.execute(f"INSERT INTO main.{table} SELECT * FROM temp.new_{table}")
    version = uuid.uuid4().hex
    _write_log(conn, action, reason.strip(), plan, version)
    _write_record(
        conn,
        {
            "state": STATE_ENABLED,
            "version": version,
            "since": since,
            "count": plan.count_after,
            "digest": plan.digest_after,
        },
    )
    for sql in _triggers().values():
        conn.execute(sql)
    left = refusal(conn)
    if left:
        raise ProtectionError(left)
    row = conn.execute("SELECT value FROM main.meta WHERE key='priority'").fetchone()
    stale = priority_conflict(conn, row[0])
    if stale is not None:
        raise ProtectionError(
            f"條目 {stale} 的生效譯文和資料庫的來源優先序不一致，"
            "請用 disable 停用、以應用程式開啟一次重新計算後再 enable，或從備份還原"
        )
    return plan


def disable(conn: sqlite3.Connection, *, reason: str) -> None:
    """停用（在呼叫端的寫入交易內）：移除觸發器，清單與變更紀錄保留供查閱。"""
    if not reason.strip():
        raise ProtectionError("請填寫變更原因")
    record = _record(conn)
    if record is None and not _objects(conn):
        raise ProtectionError("保護清單尚未啟用")
    known = record or {}
    if known.get("state") == STATE_DISABLED and not _structure_problem(conn, record):
        raise ProtectionError("保護清單已經停用")
    before, _usable = _recorded(conn)
    if known.get("state") != STATE_DISABLED and status(conn).problem:
        # 生效譯文可能就是壞掉的部分：讓應用程式下次開啟時全部重新計算
        conn.execute("DELETE FROM main.meta WHERE key='effective_priority_version'")
    _drop_triggers(conn)
    _ensure_log(conn)
    version = uuid.uuid4().hex
    plan = ProtectionPreview(
        count_before=len(before),
        count_after=0,
        removed=tuple(before),
        digest_before=known.get("digest", ""),
    )
    _write_log(conn, "disable", reason.strip(), plan, version)
    _write_record(
        conn,
        {
            "state": STATE_DISABLED,
            "version": version,
            "since": known.get("since") or _now(),
            "count": 0,
            "digest": "",
        },
    )


__all__ = [
    "META_KEY",
    "MIN_SCHEMA_VERSION",
    "STATE_BROKEN",
    "STATE_DISABLED",
    "STATE_ENABLED",
    "STATE_NEVER",
    "ProtectionError",
    "ProtectionPreview",
    "ProtectionStatus",
    "apply",
    "disable",
    "entry_ids",
    "is_enabled",
    "marker",
    "preview",
    "priority_conflict",
    "refusal",
    "reinstall_triggers",
    "status",
]
