"""禁止改寫的條目清單：資料庫旁的 ``protected_entries.txt``。

清單一行一個條目編號（``#`` 之後是註解）；沒有這個檔案就完全不影響寫入。可寫連線開啟時，
把編號放進連線專用的暫存表並安裝暫存觸發器，所以所有批次、審核、掃描與復原都受同一道檢查，
不必各自記得過濾，也不會在資料庫檔案留下任何結構。

碰到清單內的條目時整個交易回復：不跳過、不寫入一部分，由錯誤訊息指出條目。寫入相同內容
（例如重新掃描到一樣的譯文）不算改寫。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

PROTECTED_LIST_NAME = "protected_entries.txt"
_MARK = "protected_entry_blocked"

# 事件 -> (資料表, 條件, 取得條目編號的運算式)；內容沒有變動的 UPDATE 不算改寫
_TRANSLATION_CHANGED = (
    "(OLD.zh_tw IS NOT NEW.zh_tw OR OLD.zh_cn IS NOT NEW.zh_cn "
    "OR OLD.checker IS NOT NEW.checker "
    "OR OLD.review_status IS NOT NEW.review_status OR OLD.source IS NOT NEW.source "
    "OR OLD.{owner} IS NOT NEW.{owner})"
)
_VARIANT_ENTRY = "(SELECT entry_id FROM main.entry_variant WHERE id={row}.variant_id)"
_RULES = (
    ("translation", "AFTER INSERT", "1", "NEW.entry_id"),
    (
        "translation",
        "BEFORE UPDATE",
        _TRANSLATION_CHANGED.format(owner="entry_id"),
        "OLD.entry_id",
    ),
    ("translation", "BEFORE DELETE", "1", "OLD.entry_id"),
    ("variant_translation", "AFTER INSERT", "1", _VARIANT_ENTRY.format(row="NEW")),
    (
        "variant_translation",
        "BEFORE UPDATE",
        _TRANSLATION_CHANGED.format(owner="variant_id"),
        _VARIANT_ENTRY.format(row="OLD"),
    ),
    ("variant_translation", "BEFORE DELETE", "1", _VARIANT_ENTRY.format(row="OLD")),
    ("entry_variant", "AFTER INSERT", "1", "NEW.entry_id"),
    ("entry_variant", "BEFORE DELETE", "1", "OLD.entry_id"),
    (
        "entry_variant",
        "BEFORE UPDATE",
        "(OLD.entry_id IS NOT NEW.entry_id OR OLD.en_us IS NOT NEW.en_us)",
        "OLD.entry_id",
    ),
    # 改掛到清單條目底下也算改寫；上面的更新規則只看原本的擁有者
    (
        "entry_variant",
        "AFTER UPDATE",
        "OLD.entry_id IS NOT NEW.entry_id",
        "NEW.entry_id",
    ),
    (
        "translation",
        "AFTER UPDATE",
        "OLD.entry_id IS NOT NEW.entry_id",
        "NEW.entry_id",
    ),
    (
        "variant_translation",
        "AFTER UPDATE",
        "OLD.variant_id IS NOT NEW.variant_id",
        _VARIANT_ENTRY.format(row="NEW"),
    ),
    (
        "entry",
        "BEFORE UPDATE",
        (
            "(OLD.id IS NOT NEW.id OR OLD.kind IS NOT NEW.kind "
            "OR OLD.mc_version IS NOT NEW.mc_version OR OLD.mod_id IS NOT NEW.mod_id "
            "OR OLD.key IS NOT NEW.key OR OLD.en_us IS NOT NEW.en_us)"
        ),
        "OLD.id",
    ),
    ("entry", "BEFORE DELETE", "1", "OLD.id"),
)


class ProtectedEntryError(sqlite3.IntegrityError):
    """寫入會改到禁止改寫清單內的條目；整個交易已回復。"""


class ProtectedEntries:
    """一條可寫連線上的禁止改寫檢查。"""

    def __init__(self, conn: sqlite3.Connection, db_path: Path) -> None:
        self._path = db_path.with_name(PROTECTED_LIST_NAME)
        self._blocked: int | None = None
        ids = _read_ids(self._path)
        self.count = len(ids)
        if ids:
            self._install(conn, ids)

    def _install(self, conn: sqlite3.Connection, ids: set[int]) -> None:
        conn.create_function("note_protected_entry", 1, self._note)
        # 讓 REPLACE 取代既有列時也觸發刪除檢查（SQLite 預設不觸發）
        conn.execute("PRAGMA recursive_triggers = ON")
        conn.execute("CREATE TEMP TABLE protected_entry (id INTEGER PRIMARY KEY)")
        conn.executemany(
            "INSERT INTO temp.protected_entry (id) VALUES (?)", ((i,) for i in ids)
        )
        for number, (table, event, changed, entry) in enumerate(_RULES):
            conn.execute(
                f"CREATE TEMP TRIGGER protected_{number} {event} ON main.{table} "
                f"WHEN {changed} "
                f"AND EXISTS (SELECT 1 FROM temp.protected_entry WHERE id={entry}) "
                f"BEGIN SELECT note_protected_entry({entry}); "
                f"SELECT RAISE(ABORT, '{_MARK}'); END"
            )
        conn.commit()

    def _note(self, entry_id: int) -> None:
        self._blocked = entry_id

    def require_same_choice(
        self, conn: sqlite3.Connection, before: str, after: str
    ) -> None:
        """來源優先序由 ``before`` 換成 ``after`` 時，清單條目生效的譯文與審核狀態都要不變。

        兩個參數都是以 ``t`` 指譯文列的排序運算式。
        """
        if not self.count:
            return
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
                raise ProtectedEntryError(
                    f"新的來源優先序會換掉條目 {row[0]} 的生效譯文，它在禁止改寫清單"
                    f"（{self._path.name}），所以沒有套用。請把來源優先序改回，"
                    "或確認後從清單移除它"
                )

    def explain(self, error: BaseException) -> ProtectedEntryError | None:
        """把觸發器的錯誤換成指出條目與清單位置的訊息；其他錯誤回傳 ``None``。"""
        if not isinstance(error, sqlite3.IntegrityError) or _MARK not in str(error):
            return None
        return ProtectedEntryError(
            f"條目 {self._blocked} 在禁止改寫清單（{self._path.name}），"
            "這次操作全部沒有寫入。請從選取範圍排除它，或確認後從清單移除並重新開啟資料庫"
        )


def _read_ids(path: Path) -> set[int]:
    """讀取清單；有看不懂的行就拒絕，避免以為有保護、實際上漏掉。"""
    if not path.is_file():
        return set()
    ids: set[int] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        if not (text.isascii() and text.isdigit()):
            raise ValueError(f"{path.name} 第 {number} 行不是條目編號：{text[:40]}")
        ids.add(int(text))
    return ids


__all__ = ["PROTECTED_LIST_NAME", "ProtectedEntries", "ProtectedEntryError"]
