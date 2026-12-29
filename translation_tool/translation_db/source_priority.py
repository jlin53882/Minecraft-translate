"""資料庫共用的來源優先序（``meta.priority``）：讀取、變更前預覽與變更紀錄。

生效譯文依這個順序選出，所以它屬於資料庫，不是某次開啟的參數。一般開啟、背景工作與工具都沿用已儲存的
值；只有建立資料庫、使用者套用設定，以及登錄或清除自訂來源會經過這裡更新。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from translation_tool.translation_db.schema import SOURCE_NAMES

KEY = "priority"
LOG_KEY = "priority_log"
LOG_LIMIT = 200  # 只留最近的變更紀錄
EXAMPLE_LIMIT = 20


@dataclass(frozen=True)
class StoredPriority:
    """已儲存的優先序；``problem`` 有值時 ``codes`` 是空的。"""

    codes: tuple[int, ...] = ()
    problem: str = ""
    exists: bool = True


@dataclass(frozen=True)
class PriorityExample:
    """優先序改變後會換掉的一筆內容。"""

    entry_id: int
    key: str
    old_source: int
    new_source: int
    old_zh_tw: str
    new_zh_tw: str


@dataclass(frozen=True)
class PriorityPreview:
    """改用新優先序會影響的筆數（主原文加其他原文）；``token`` 供套用時確認資料沒有變。"""

    current: tuple[int, ...]
    proposed: tuple[int, ...]
    text_changes: int
    source_changes: int
    review_changes: int
    examples: tuple[PriorityExample, ...]
    token: str
    uncertain: int = 0  # 優先序遺失後，無法確認原本選用哪個來源的其他原文


class PriorityChangedError(ValueError):
    """預覽之後，優先序或資料已經改變。"""


def parse(value: str | None) -> StoredPriority:
    """解讀儲存的文字；看不懂時說明原因，不猜測。"""
    if value is None or not value.strip():
        return StoredPriority(problem="來源優先序沒有紀錄", exists=False)
    parts = [part.strip() for part in value.split(",")]
    if not all(part.isascii() and part.isdigit() for part in parts):
        return StoredPriority(problem=f"來源優先序的紀錄無法解讀：{value[:60]}")
    codes = tuple(int(part) for part in parts)
    if len(set(codes)) != len(codes):
        return StoredPriority(problem=f"來源優先序的紀錄有重複的來源：{value[:60]}")
    return StoredPriority(codes)


def read(conn: sqlite3.Connection) -> StoredPriority:
    """目前的優先序。已有條目卻沒有紀錄算異常，不當成新資料庫重新初始化。"""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    stored = parse(row[0] if row else None)
    if not stored.exists and conn.execute("SELECT 1 FROM entry LIMIT 1").fetchone():
        return StoredPriority(problem=stored.problem)
    return stored


def refusal(stored: StoredPriority) -> str:
    """這份優先序不能用來寫入的原因；可以寫入時是空字串。

    全新資料庫還沒有紀錄，可以初始化；沒有登錄名稱的自訂代碼照樣有效。
    """
    return stored.problem if stored.exists and not stored.codes else ""


def unknown_codes(codes: Iterable[int], registered: Iterable[int]) -> tuple[int, ...]:
    """既不是內建、也沒有登錄名稱的來源代碼。"""
    known = {*SOURCE_NAMES, *registered}
    return tuple(code for code in codes if code not in known)


def to_text(codes: Iterable[int]) -> str:
    return ",".join(str(int(code)) for code in codes)


def keep_custom_codes(wanted: Iterable[int], *known: Iterable[int]) -> tuple[int, ...]:
    """把 ``known`` 裡沒列到的自訂或未知來源接在 ``wanted`` 後面，不讓它們無聲消失。"""
    order = list(dict.fromkeys(int(code) for code in wanted))
    extra = {int(c) for codes in known for c in codes if int(c) not in SOURCE_NAMES}
    return tuple(order + sorted(extra - set(order)))


def write(
    conn: sqlite3.Connection,
    codes: tuple[int, ...],
    reason: str,
    *,
    changes: int | None = None,
) -> None:
    """寫入優先序並留下變更紀錄（在呼叫端的寫入交易內）；相同就不寫。

    呼叫端負責讓生效譯文跟上：重新計算，或確認改到的來源沒有任何資料。
    """
    row = conn.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    before, after = row[0] if row else None, to_text(codes)
    if before == after:
        return
    _put(conn, KEY, after)
    entry = {
        "at": datetime.now(UTC).replace(tzinfo=None).isoformat(" ", "seconds"),
        "from": before,
        "to": after,
        "reason": reason,
        "changes": changes,
    }
    log = [*read_log(conn), entry][-LOG_LIMIT:]
    _put(conn, LOG_KEY, json.dumps(log, ensure_ascii=False))


def _put(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def read_log(conn: sqlite3.Connection) -> list[dict]:
    """優先序的變更紀錄（舊的在前）；讀不懂就當作沒有。"""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (LOG_KEY,)).fetchone()
    try:
        data = json.loads(row[0]) if row else []
    except (TypeError, ValueError):
        return []
    return [item for item in data if isinstance(item, dict)] if data else []


def _swaps_sql(before: str, after: str) -> str:
    """兩種排序選出不同來源的列；只有一個來源的條目不可能改變，先排除。"""

    def part(table: str, owner: str, entry: str) -> str:
        choice = (
            f"(SELECT t.source FROM {table} t WHERE t.{owner}=g.owner "
            "AND t.zh_tw<>'' ORDER BY {order} LIMIT 1)"
        )
        return (
            f"SELECT {entry} AS entry_id, o.zh_tw AS old_tw, n.zh_tw AS new_tw, "
            "o.source AS old_source, n.source AS new_source, "
            "o.review_status AS old_review, n.review_status AS new_review "
            f"FROM (SELECT {owner} AS owner FROM {table} WHERE zh_tw<>'' "
            f"GROUP BY {owner} HAVING COUNT(*)>1) g "
            f"JOIN {table} o ON o.{owner}=g.owner "
            f"AND o.source={choice.format(order=before)} "
            f"JOIN {table} n ON n.{owner}=g.owner "
            f"AND n.source={choice.format(order=after)} "
            "WHERE o.source<>n.source"
        )

    return (
        part("translation", "entry_id", "g.owner")
        + " UNION ALL "
        + part(
            "variant_translation",
            "variant_id",
            "(SELECT entry_id FROM entry_variant WHERE id=g.owner)",
        )
    )


def _recorded_swaps_sql(after: str) -> str:
    """目前實際生效的列和新排序選出的不同；其他原文沒有保存選用結果，不在內。"""
    return (
        "SELECT n.entry_id, COALESCE(e.zh_tw, '') AS old_tw, n.zh_tw AS new_tw, "
        "COALESCE(e.source, -1) AS old_source, n.source AS new_source, "
        "e.review_status, n.review_status FROM translation n "
        "LEFT JOIN effective e ON e.entry_id=n.entry_id "
        "WHERE n.zh_tw<>'' AND n.source=(SELECT t.source FROM translation t "
        f"WHERE t.entry_id=n.entry_id AND t.zh_tw<>'' ORDER BY {after} LIMIT 1) "
        "AND (e.source IS NOT n.source OR e.zh_tw IS NOT n.zh_tw "
        "OR e.review_status IS NOT n.review_status)"
    )


def uncertain_variants(conn: sqlite3.Connection) -> int:
    """有多個來源、內容又不同的其他原文數；優先序遺失後看不出原本選用哪一個。"""
    return conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM variant_translation WHERE zh_tw<>'' "
        "GROUP BY variant_id HAVING COUNT(*)>1 AND (COUNT(DISTINCT zh_tw)>1 "
        "OR COUNT(DISTINCT COALESCE(review_status,''))>1))"
    ).fetchone()[0]


def swaps(
    conn: sqlite3.Connection, before: str | None, after: str
) -> tuple[int, int, int, tuple[PriorityExample, ...]]:
    """``(譯文不同, 來源不同, 審核狀態不同, 範例)``；參數是以 ``t`` 指譯文列的排序運算式。

    ``before`` 為 ``None`` 表示原本的優先序已經遺失，改和目前實際生效的內容比較。
    """
    sql = _recorded_swaps_sql(after) if before is None else _swaps_sql(before, after)
    rows = conn.execute(sql).fetchall()
    text = [row for row in rows if row[1] != row[2]]
    review = sum(row[5] != row[6] for row in rows)
    examples = []
    for entry_id, old_tw, new_tw, old_source, new_source, *_ in (text or rows)[
        :EXAMPLE_LIMIT
    ]:
        key = conn.execute("SELECT key FROM entry WHERE id=?", (entry_id,)).fetchone()
        examples.append(
            PriorityExample(entry_id, key[0], old_source, new_source, old_tw, new_tw)
        )
    return len(text), len(rows), review, tuple(examples)


def token(current: str, proposed: tuple[int, ...], generation: str) -> str:
    raw = json.dumps([current, to_text(proposed), generation])
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


__all__ = [
    "KEY",
    "LOG_KEY",
    "PriorityChangedError",
    "PriorityExample",
    "PriorityPreview",
    "StoredPriority",
    "keep_custom_codes",
    "parse",
    "read",
    "read_log",
    "refusal",
    "swaps",
    "to_text",
    "token",
    "uncertain_variants",
    "unknown_codes",
    "write",
]
