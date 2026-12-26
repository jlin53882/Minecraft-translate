"""required_structure.py

各 schema 版本一定要有的資料表與欄位。

開啟流程會以 ``CREATE TABLE IF NOT EXISTS`` 補建資料表，所以既有資料庫缺少核心資料表時，必須在
補建之前擋下：補出來的空表會讓既有譯文看起來像從未翻譯過，內容因此重新送給模型並寫回資料庫。

這裡只列遺失後會影響查詢、寫回或無法重算的資料。其餘資料表可以安全補建：統計與衍生資料
（``stat_*``、``entry_activity``、``effective`` 與 ``entry`` 的衍生欄位）能從現有資料重算；清理與合併
批次、掃描紀錄、內容問題、來源引用及智慧審查紀錄遺失時只少了紀錄，不影響譯文。
"""

from __future__ import annotations

import sqlite3

# 資料表 → ((起始 schema 版本, 該版本起一定有的欄位), ...)
_REQUIRED: dict[str, tuple[tuple[int, str], ...]] = {
    "meta": ((1, "key value"),),
    "entry": ((1, "id kind mc_version mod_id key en_us created_at"),),
    "translation": (
        (1, "id entry_id source zh_tw zh_cn checker updated_at"),
        (2, "review_status"),
        (3, "created_at revision"),
    ),
    "effective": ((1, "entry_id zh_tw source checker"), (2, "review_status")),
    "history": (
        (
            1,
            "id entry_id batch at actor action old_zh_tw new_zh_tw prev_manual note",
        ),
        (2, "prev_checker prev_review_status new_checker new_review_status"),
        (3, "prev_revision new_revision"),
        (5, "source_id repair_prev_zh_tw"),
        (10, "projection_state"),
    ),
    "src_change": ((1, "id kind mc_version mod_id key old_en new_en detected_at"),),
    "entry_origin": (
        (
            15,
            (
                "id entry_id pack_scope source_kind source_path selector source_hash "
                "format_profile created_at"
            ),
        ),
        (17, "source_locale"),
    ),
    "entry_variant": ((18, "id entry_id en_us first_seen last_seen"),),
    "variant_translation": (
        (
            18,
            (
                "id variant_id source zh_tw zh_cn checker review_status created_at "
                "updated_at revision"
            ),
        ),
    ),
    "variant_history": (
        (
            20,
            (
                "id variant_id batch at actor action source old_zh_tw old_checker "
                "old_review_status new_zh_tw new_checker new_review_status"
            ),
        ),
    ),
}

CORE_TABLES = frozenset(
    name
    for name, steps in _REQUIRED.items()
    if steps[0][0] == 1 and name != "src_change"
)


def required_columns(version: int) -> dict[str, tuple[str, ...]]:
    """``version`` 版資料庫一定要有的資料表與欄位。"""
    return {
        table: tuple(
            column
            for since, columns in steps
            if since <= version
            for column in columns.split()
        )
        for table, steps in _REQUIRED.items()
        if steps[0][0] <= version
    }


def missing_structure(conn: sqlite3.Connection, version: int) -> list[str]:
    """缺少的資料表（``translation``）與欄位（``history.source_id``）；完整時回傳空串列。

    只認真正的資料表：同名的檢視不算。
    """
    actual: dict[str, set[str]] = {}
    for table, column in conn.execute(
        "SELECT m.name, c.name FROM sqlite_schema m, pragma_table_info(m.name) c "
        "WHERE m.type='table' AND m.name IN "
        f"({','.join('?' * len(_REQUIRED))})",
        tuple(_REQUIRED),
    ):
        actual.setdefault(table, set()).add(column)
    missing: list[str] = []
    for table, columns in required_columns(version).items():
        if table not in actual:
            missing.append(table)
        else:
            missing += [f"{table}.{c}" for c in columns if c not in actual[table]]
    return missing
