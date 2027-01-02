"""禁止改寫的條目清單：可寫連線上的檢查與錯誤說明。

清單有兩種來源：

* 資料庫內的清單（見 ``entry_protection``）：啟用後以它為準，由永久觸發器執行。旁邊若有內容不同的
  清單檔就拒絕可寫開啟，避免以為改檔案就會生效。
* 資料庫旁的 ``protected_entries.txt``：沒有啟用資料庫內清單時使用。一行一個條目編號（``#`` 之後是
  註解）；沒有這個檔案就完全不影響寫入。編號放進連線專用的暫存表並安裝暫存觸發器，不會在資料庫檔案
  留下任何結構。

碰到清單內的條目時整個交易回復：不跳過、不寫入一部分，由錯誤訊息指出條目。寫入相同內容
（例如重新掃描到一樣的譯文）不算改寫。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from translation_tool.translation_db.entry_protection import (
    entry_count,
    entry_ids,
    is_enabled,
    priority_conflict,
)
from translation_tool.translation_db.entry_protection import (
    refusal as list_refusal,
)
from translation_tool.translation_db.protected_rules import (
    BLOCKED,
    EFFECTIVE_BLOCKED,
    LIST_LOCKED,
    PRIORITY_BLOCKED,
    RULES,
    SOURCE_BLOCKED,
)

PROTECTED_LIST_NAME = "protected_entries.txt"
_MAX_ID = 2**63 - 1  # SQLite INTEGER 的上限
_MAX_DIGITS = 40

_DERIVED_MESSAGES = {
    EFFECTIVE_BLOCKED: "這次操作會換掉受保護條目的生效譯文",
    PRIORITY_BLOCKED: "新的來源優先序會換掉受保護條目的生效譯文、來源或審核狀態",
    SOURCE_BLOCKED: "這次操作會移除或改掉受保護條目使用的自訂來源",
    LIST_LOCKED: "保護清單只能用 tools/protection.py 變更",
}


class ProtectedEntryError(sqlite3.IntegrityError):
    """寫入會改到禁止改寫清單內的條目；整個交易已回復。"""


class ProtectedEntries:
    """一條可寫連線上的禁止改寫檢查。"""

    def __init__(self, conn: sqlite3.Connection, db_path: Path) -> None:
        self._path = db_path.with_name(PROTECTED_LIST_NAME)
        self._blocked: int | None = None
        self.in_database = is_enabled(conn)
        self.where = "資料庫內的保護清單" if self.in_database else self._path.name
        ids = set() if self.in_database else read_list_file(self._path)
        self.count = entry_count(conn) if self.in_database else len(ids)
        if self.count:
            self._install(conn, ids)

    def _install(self, conn: sqlite3.Connection, ids: set[int]) -> None:
        conn.create_function("note_protected_entry", 1, self._note)
        # 讓 REPLACE 取代既有列時也觸發刪除檢查（SQLite 預設不觸發）
        conn.execute("PRAGMA recursive_triggers = ON")
        listed = "SELECT 1 FROM main.protected_entry WHERE entry_id"
        if not self.in_database:
            listed = "SELECT 1 FROM temp.protected_entry WHERE id"
            conn.execute("CREATE TEMP TABLE protected_entry (id INTEGER PRIMARY KEY)")
            conn.executemany(
                "INSERT INTO temp.protected_entry (id) VALUES (?)", ((i,) for i in ids)
            )
        # 資料庫內清單另有永久觸發器；這裡的暫存觸發器用來指出是哪個條目
        for number, (table, event, changed, entry) in enumerate(RULES):
            conn.execute(
                f"CREATE TEMP TRIGGER protected_{number} {event} ON main.{table} "
                f"WHEN {changed} AND EXISTS ({listed}={entry}) "
                f"BEGIN SELECT note_protected_entry({entry}); "
                f"SELECT RAISE(ABORT, '{BLOCKED}'); END"
            )
        conn.commit()

    def contains(self, conn: sqlite3.Connection, entry_id: int) -> bool:
        """條目是否在清單內；非必要的改寫先用它略過，避免整批因為一筆而回復。"""
        if not self.count:
            return False
        table, column = (
            ("main.protected_entry", "entry_id")
            if self.in_database
            else ("temp.protected_entry", "id")
        )
        row = conn.execute(
            f"SELECT 1 FROM {table} WHERE {column}=?", (entry_id,)
        ).fetchone()
        return row is not None

    def _note(self, entry_id: int) -> None:
        self._blocked = entry_id

    def require_same_choice(
        self, conn: sqlite3.Connection, before: str | None, after: str, value: str
    ) -> None:
        """來源優先序改變時，清單條目生效的內容都要不變。

        ``before``、``after`` 是以 ``t`` 指譯文列的排序運算式；``value`` 是新優先序存進資料庫的寫法。
        ``before`` 為 ``None`` 表示原本的優先序已經遺失，改和目前實際生效的內容比較。
        """
        if not self.count:
            return
        if self.in_database:
            entry = priority_conflict(conn, value)
        elif before is not None:
            entry = _swapped_entry(conn, before, after)
        else:
            entry = _changed_from_effective(conn, after)
            unsure = _uncertain_entry(conn) if entry is None else None
            if unsure is not None:
                raise ProtectedEntryError(
                    f"來源優先序的紀錄已經遺失，無法確認條目 {unsure} 的其他原文原本選用"
                    f"哪個譯文，它在禁止改寫清單（{self.where}），所以沒有套用。"
                    "請從備份還原，或確認後從清單移除它"
                )
        if entry is not None:
            raise ProtectedEntryError(
                f"新的來源優先序會換掉條目 {entry} 的生效譯文，它在禁止改寫清單"
                f"（{self.where}），所以沒有套用。請把來源優先序改回，"
                "或確認後從清單移除它"
            )

    def explain(self, error: BaseException) -> ProtectedEntryError | None:
        """把觸發器的錯誤換成指出條目與清單位置的訊息；其他錯誤回傳 ``None``。"""
        if not isinstance(error, sqlite3.IntegrityError) or BLOCKED not in str(error):
            return None
        derived = _DERIVED_MESSAGES.get(str(error))
        if derived:
            return ProtectedEntryError(
                f"{derived}，這次操作全部沒有寫入（{self.where}）"
            )
        listed = "" if self._blocked is None else f" {self._blocked} "
        return ProtectedEntryError(
            f"條目{listed}在禁止改寫清單（{self.where}），"
            "這次操作全部沒有寫入。請從選取範圍排除它，或確認後從清單移除並重新開啟資料庫"
        )


def _swapped_entry(conn: sqlite3.Connection, before: str, after: str) -> int | None:
    """清單檔的條目中，兩種排序選出的譯文或審核狀態不同的第一筆。"""
    for table, owner, entry, join in (
        ("translation", "entry_id", "t.entry_id", ""),
        (
            "variant_translation",
            "variant_id",
            "v.entry_id",
            "JOIN main.entry_variant v ON v.id=t.variant_id",
        ),
    ):
        row = conn.execute(
            f"SELECT entry FROM (SELECT {entry} AS entry, t.{owner} AS owner, "
            "t.zh_tw, t.review_status, "
            f"ROW_NUMBER() OVER (PARTITION BY t.{owner} ORDER BY {before}) AS a, "
            f"ROW_NUMBER() OVER (PARTITION BY t.{owner} ORDER BY {after}) AS b "
            f"FROM main.{table} t {join} "
            f"WHERE t.zh_tw<>'' AND {entry} IN (SELECT id FROM temp.protected_entry)"
            ") GROUP BY owner HAVING "
            "MAX(CASE WHEN a=1 THEN zh_tw END) IS NOT "
            "MAX(CASE WHEN b=1 THEN zh_tw END) OR "
            "MAX(CASE WHEN a=1 THEN review_status END) IS NOT "
            "MAX(CASE WHEN b=1 THEN review_status END) LIMIT 1"
        ).fetchone()
        if row is not None:
            return row[0]
    return None


def _changed_from_effective(conn: sqlite3.Connection, after: str) -> int | None:
    """清單檔的條目中，目前生效的譯文或審核狀態和新排序選出的不同的第一筆。"""
    row = conn.execute(
        "SELECT p.id FROM temp.protected_entry p "
        "LEFT JOIN main.effective e ON e.entry_id=p.id "
        "LEFT JOIN main.translation n ON n.entry_id=p.id AND n.source=("
        "SELECT t.source FROM main.translation t WHERE t.entry_id=p.id "
        f"AND t.zh_tw<>'' ORDER BY {after} LIMIT 1) "
        "WHERE e.zh_tw IS NOT n.zh_tw OR e.review_status IS NOT n.review_status LIMIT 1"
    ).fetchone()
    return None if row is None else row[0]


def _uncertain_entry(conn: sqlite3.Connection) -> int | None:
    """清單檔的條目中，其他原文有多個不同內容、看不出原本選用哪一個的第一筆。"""
    row = conn.execute(
        "SELECT v.entry_id FROM main.entry_variant v "
        "JOIN main.variant_translation t ON t.variant_id=v.id AND t.zh_tw<>'' "
        "WHERE v.entry_id IN (SELECT id FROM temp.protected_entry) GROUP BY v.id "
        "HAVING COUNT(DISTINCT t.zh_tw)>1 "
        "OR COUNT(DISTINCT COALESCE(t.review_status,''))>1 LIMIT 1"
    ).fetchone()
    return None if row is None else row[0]


def refusal(conn: sqlite3.Connection, db_path: Path) -> str:
    """任何寫入之前的完整核對：資料庫內清單要完好，旁邊的清單檔不可與它不同。"""
    problem = list_refusal(conn)
    path = db_path.with_name(PROTECTED_LIST_NAME)
    if problem or not path.is_file() or not is_enabled(conn):
        return problem
    listed, stored = read_list_file(path), entry_ids(conn)
    if listed == stored:
        return ""
    return (
        f"資料庫內已啟用保護清單，但旁邊的 {path.name} 內容不同"
        f"（檔案多 {len(listed - stored)} 筆、少 {len(stored - listed)} 筆），已停止寫入。"
        "請用 tools/protection.py 的 preview 核對：要採用檔案就執行 update，"
        "要沿用資料庫內的清單就把檔案移到別處"
    )


def read_id_list(path: Path) -> list[int]:
    """讀取清單檔的編號；有看不懂的行就拒絕，避免以為有保護、實際上漏掉。"""
    ids: list[int] = []
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        valid = text.isascii() and text.isdigit() and len(text) <= _MAX_DIGITS
        if not valid or int(text) > _MAX_ID:
            raise ValueError(f"{path.name} 第 {number} 行不是條目編號：{text[:40]}")
        ids.append(int(text))
    return ids


def read_list_file(path: Path) -> set[int]:
    """資料庫旁的清單檔；沒有檔案就是空的。"""
    return set(read_id_list(path)) if path.is_file() else set()


__all__ = [
    "PROTECTED_LIST_NAME",
    "ProtectedEntries",
    "ProtectedEntryError",
    "read_id_list",
    "read_list_file",
    "refusal",
]
