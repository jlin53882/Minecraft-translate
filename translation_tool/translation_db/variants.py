"""variants.py

同一個條目的「其他原文」（變體）與其譯文。

``entry`` 對 ``(類型, 版本, 模組, 鍵值)`` 只存一份主原文；模組更新或不同整合包讓同一個鍵值
出現不同原文時，另一份原文與它的譯文存在 ``entry_variant`` / ``variant_translation``
（與 ``entry`` / ``translation`` 同形）。決策與取捨見 ``docs/adr/0007-moddb-source-variants.md``。

變體相關資料表（含操作記錄 ``variant_history``）的寫入只在本模組（掃描、AI 寫回、清理與
合併）與 ``variant_edits``（使用者的儲存、審核、還原、刪除）：其他模組只呼叫這兩個模組的
函式，不直接寫 SQL。變體只影響流水線的
譯文查詢（``TranslationResolver`` 讀 ``load_rows``）；條目清單、統計、審核、跨版本沿用
都只看 ``entry``／``effective``，不受影響。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from translation_tool.translation_db.content_identity import same_original
from translation_tool.translation_db.schema import stored_schema_version


@dataclass(frozen=True)
class VariantRow:
    """條目的一份其他原文與目前生效的譯文（還沒有譯文時 ``zh_tw`` 為空）。"""

    en_us: str
    zh_tw: str
    source: int | None
    review_status: str | None
    last_seen: str


# 其他原文「沒有譯文」：沒有任何 ``zh_tw`` 不是空字串的譯文（不論來源）。``v`` 是 ``entry_variant``。
# 批次機翻的候選與範圍筆數（``untranslated_rows``、``count_untranslated``）共用同一個定義，兩邊的筆數才會一致。
UNTRANSLATED_SQL = (
    "NOT EXISTS (SELECT 1 FROM variant_translation t "
    "WHERE t.variant_id = v.id AND t.zh_tw <> '')"
)


def tables_available(conn: sqlite3.Connection) -> bool:
    """變體表是否存在（舊版 schema 的資料庫以唯讀開啟時不會升級，沒有這兩張表）。"""
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('entry_variant', 'variant_translation')"
    ).fetchone()
    return bool(row and row[0] == 2)


def load_rows(
    conn: sqlite3.Connection, group_expr: str, rank_expr: str, mod_id: str
) -> list[tuple[str, str, str, str, str, int]]:
    """一個模組所有變體的生效譯文，欄位與 ``repository.load_mod`` 相同。

    ``(類型, 鍵值, 原文, 版本, 譯文, 來源)``。``group_expr``／``rank_expr`` 是 ``t``
    （``variant_translation``）別名的來源排序運算式（與條目的生效譯文同一套優先序）：
    SQL 只取回運算式的值、不排序（臨時排序的成本隨模組的變體數成長），每個變體取
    ``(group, rank)`` 最小的譯文，同分取先出現者。沒有變體表時回傳空串列。
    CROSS JOIN 讓 SQLite 從該模組的條目出發逐層探查，不掃整張譯文表。
    """
    if not tables_available(conn) and stored_schema_version(conn) < 18:
        return []  # 目前版本開啟後才消失時不當成沒有譯文，由下面的查詢回報錯誤
    rows = conn.execute(
        f"""
        SELECT v.id, e.kind, e.key, v.en_us, e.mc_version, t.zh_tw, t.source,
               {group_expr}, {rank_expr}
        FROM entry e
        CROSS JOIN entry_variant v ON v.entry_id = e.id
        CROSS JOIN variant_translation t ON t.variant_id = v.id
        WHERE e.mod_id = ? AND t.zh_tw <> ''
        """,
        (mod_id,),
    ).fetchall()
    best: dict[int, tuple[tuple[int, int], tuple[str, str, str, str, str, int]]] = {}
    for vid, kind, key, en_us, version, zh_tw, source, group, rank in rows:
        order = (group, rank)
        if vid not in best or order < best[vid][0]:
            best[vid] = (order, (kind, key, en_us, version, zh_tw, source))
    return [row for _order, row in best.values()]


def variant_id(conn: sqlite3.Connection, entry_id: int, en_us: str) -> int | None:
    """條目上原文完全相同的變體編號；沒有回傳 None（只比對完全相同的原文）。"""
    row = conn.execute(
        "SELECT id FROM entry_variant WHERE entry_id=? AND en_us=?",
        (entry_id, en_us),
    ).fetchone()
    return None if row is None else int(row[0])


def _loose_variant_id(
    conn: sqlite3.Connection, entry_id: int, en_us: str
) -> int | None:
    """條目上與 ``en_us`` 視為同一句（``same_original``：只差大小寫或同一行內空白，
    且沒有硬結構差異）的其他原文；沒有逐字相同的才找。"""
    row = conn.execute("SELECT kind FROM entry WHERE id=?", (entry_id,)).fetchone()
    if row is None:
        return None
    for vid, existing in conn.execute(
        "SELECT id, en_us FROM entry_variant WHERE entry_id=?", (entry_id,)
    ).fetchall():
        if same_original(row[0], existing, en_us):
            return int(vid)
    return None


def ensure_variant(conn: sqlite3.Connection, entry_id: int, en_us: str) -> int:
    """取得（沒有就建立）條目上這份原文的變體，並更新「最後被看到」時間。

    只差大小寫或同一行內空白的原文視為同一份（與主原文的「原文已變動」判斷一致），
    不會為它多建一份。
    """
    found = variant_id(conn, entry_id, en_us)
    if found is None:
        found = _loose_variant_id(conn, entry_id, en_us)
    if found is not None:
        conn.execute(
            "UPDATE entry_variant SET last_seen=CURRENT_TIMESTAMP WHERE id=?",
            (found,),
        )
        return found
    cursor = conn.execute(
        "INSERT INTO entry_variant (entry_id, en_us) VALUES (?, ?)",
        (entry_id, en_us),
    )
    return int(cursor.lastrowid or 0)


def add_translation(
    conn: sqlite3.Connection,
    entry_id: int,
    en_us: str,
    source: int,
    zh_tw: str,
    zh_cn: str = "",
) -> bool:
    """把譯文寫成條目某份其他原文的變體譯文（只新增、不覆蓋）。

    回傳是否真的新增了一列；同一變體同一來源已有譯文時回傳 False。
    """
    return add_variant_translation(
        conn, ensure_variant(conn, entry_id, en_us), source, zh_tw, zh_cn
    )


def add_variant_translation(
    conn: sqlite3.Connection, vid: int, source: int, zh_tw: str, zh_cn: str = ""
) -> bool:
    """在已存在的變體上新增一個來源的譯文；回傳是否新增或補上了內容。

    只新增、不覆蓋有內容的譯文；同一來源已有一列但 ``zh_tw`` 是空字串（沒有內容的譯文
    等於沒有譯文）時補上內容，否則這份其他原文永遠停在「未翻譯」。
    """
    cursor = conn.execute(
        "INSERT INTO variant_translation (variant_id, source, zh_tw, zh_cn) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (variant_id, source) DO UPDATE SET "
        "zh_tw = excluded.zh_tw, "
        "zh_cn = CASE WHEN variant_translation.zh_cn = '' "
        "THEN excluded.zh_cn ELSE variant_translation.zh_cn END, "
        "checker = '', review_status = NULL, "
        "updated_at = CURRENT_TIMESTAMP, revision = variant_translation.revision + 1 "
        "WHERE variant_translation.zh_tw = '' AND excluded.zh_tw <> ''",
        (vid, source, zh_tw, zh_cn),
    )
    return bool(cursor.rowcount)


def entry_variants(
    conn: sqlite3.Connection, entry_id: int, group_expr: str, rank_expr: str
) -> list[VariantRow]:
    """條目的所有其他原文，新的在前；每份取優先序最高的譯文（沒有譯文則為空）。

    ``group_expr``／``rank_expr`` 同 ``load_rows``。沒有變體表（舊 schema 唯讀開啟）回傳空串列。
    """
    if not tables_available(conn):
        return []
    rows = conn.execute(
        f"""
        SELECT v.id, v.en_us, v.last_seen, t.zh_tw, t.source, t.review_status,
               {group_expr}, {rank_expr}
        FROM entry_variant v
        LEFT JOIN variant_translation t ON t.variant_id = v.id AND t.zh_tw <> ''
        WHERE v.entry_id = ?
        """,
        (entry_id,),
    ).fetchall()
    best: dict[int, tuple[tuple[int, int], VariantRow]] = {}
    for vid, en_us, last_seen, zh_tw, source, status, group, rank in rows:
        # LEFT JOIN 沒有譯文時 group／rank 為 NULL：排在任何有譯文的列之後
        order = (group, rank) if zh_tw is not None else (99, 99)
        if vid not in best or order < best[vid][0]:
            best[vid] = (
                order,
                VariantRow(en_us, zh_tw or "", source, status, last_seen),
            )
    ordered = sorted(
        best.items(), key=lambda kv: (kv[1][1].last_seen, kv[0]), reverse=True
    )
    return [row for _vid, (_order, row) in ordered]


def backfill_from_src_change(conn: sqlite3.Connection) -> tuple[int, int]:
    """把既有 ``src_change``（原文變動紀錄）登記成條目的其他原文，回傳（新增, 略過）筆數。

    只建立沒有譯文的變體（不連網、不改既有譯文）；找不到對應條目、或新原文與主原文相同的
    紀錄略過。冪等：已登記的原文不重複建立。
    """
    if not tables_available(conn):
        return 0, 0
    total = int(conn.execute("SELECT COUNT(*) FROM src_change").fetchone()[0])
    before = int(conn.execute("SELECT COUNT(*) FROM entry_variant").fetchone()[0])
    conn.execute(
        "INSERT OR IGNORE INTO entry_variant (entry_id, en_us, first_seen, last_seen) "
        "SELECT e.id, sc.new_en, sc.detected_at, sc.detected_at FROM src_change sc "
        "JOIN entry e ON e.kind = sc.kind AND e.mc_version = sc.mc_version "
        "AND e.mod_id = sc.mod_id AND e.key = sc.key "
        "WHERE sc.new_en <> '' AND sc.new_en <> e.en_us"
    )
    after = int(conn.execute("SELECT COUNT(*) FROM entry_variant").fetchone()[0])
    created = after - before
    return created, max(total - created, 0)


def _squash(text: str) -> str:
    return "".join(text.casefold().split())


def purge_trivial_untranslated(conn: sqlite3.Connection) -> int:
    """刪除與主原文「只差大小寫或空白」、且沒有任何譯文的其他原文，回傳刪除筆數。

    這種原文不算原文變動（``same_original``），``write_back`` 會把它的譯文存到主條目，
    其他原文本身永遠沒有譯文；留著會讓批次機翻每次都重送。先以去掉空白、casefold 後相同篩出候選，
    再用 ``same_original`` 複核；沒有要刪的就不寫入。資料庫內保護清單的條目保持原樣。
    """
    if not tables_available(conn):
        return 0
    from .content_identity import same_original  # 與 variants 互相引用，延後匯入
    from .entry_protection import entry_ids, is_enabled

    protected = entry_ids(conn) if is_enabled(conn) else frozenset()
    trivial = [
        vid
        for vid, kind, main, other, owner in conn.execute(
            "SELECT v.id, e.kind, e.en_us, v.en_us, e.id FROM entry_variant v "
            "JOIN entry e ON e.id = v.entry_id "
            "WHERE NOT EXISTS (SELECT 1 FROM variant_translation t WHERE t.variant_id = v.id)"
        )
        # 先用便宜的「去掉所有空白、casefold 後相同」篩（SQL 的 lower 只處理 ASCII，
        # 篩不出 ``CAFÉ``／``café``），再用 same_original 複核
        if _squash(main or "") == _squash(other or "")
        and same_original(kind, main or "", other or "")
        and owner not in protected
    ]
    for start in range(0, len(trivial), 500):
        chunk = trivial[start : start + 500]
        conn.execute(
            f"DELETE FROM entry_variant WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        )
    if trivial:
        conn.commit()
    return len(trivial)


_CHUNK = 500
VARIANT_TABLES = frozenset({"entry_variant", "variant_translation", "variant_history"})


def _marks(count: int) -> str:
    return ",".join("?" * count)


def snapshot(conn: sqlite3.Connection, entry_ids: list[int]) -> dict[str, dict]:
    """條目的其他原文與譯文（刪除前的快照，供還原）；沒有變體表時回傳空 dict。

    ``entry_variant``、``variant_translation``、``variant_history`` 各一份
    ``{columns, rows}``，與 ``cleanup`` 其他資料表的快照同形。
    """
    if not tables_available(conn):
        return {}
    variant_rows: list[list] = []
    translation_rows: list[list] = []
    variant_columns: list[str] = []
    translation_columns: list[str] = []
    all_vids: list[int] = []
    for start in range(0, len(entry_ids), _CHUNK):
        chunk = entry_ids[start : start + _CHUNK]
        cursor = conn.execute(
            f"SELECT * FROM entry_variant WHERE entry_id IN ({_marks(len(chunk))})",
            tuple(chunk),
        )
        variant_columns = [d[0] for d in cursor.description]
        found = [list(r) for r in cursor.fetchall()]
        variant_rows.extend(found)
        vids = [r[variant_columns.index("id")] for r in found]
        all_vids.extend(vids)
        for vstart in range(0, len(vids), _CHUNK):
            vchunk = vids[vstart : vstart + _CHUNK]
            cursor = conn.execute(
                "SELECT * FROM variant_translation "
                f"WHERE variant_id IN ({_marks(len(vchunk))})",
                tuple(vchunk),
            )
            translation_columns = [d[0] for d in cursor.description]
            translation_rows.extend(list(r) for r in cursor.fetchall())
    return {
        "entry_variant": {"columns": variant_columns, "rows": variant_rows},
        "variant_translation": {
            "columns": translation_columns,
            "rows": translation_rows,
        },
        "variant_history": _snapshot_history(conn, all_vids),
    }


def _history_available(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='variant_history'"
        ).fetchone()
        is not None
    )


def _snapshot_history(conn: sqlite3.Connection, vids: list[int]) -> dict:
    columns: list[str] = []
    rows: list[list] = []
    if _history_available(conn):
        for start in range(0, len(vids), _CHUNK):
            chunk = vids[start : start + _CHUNK]
            cursor = conn.execute(
                "SELECT * FROM variant_history "
                f"WHERE variant_id IN ({_marks(len(chunk))})",
                tuple(chunk),
            )
            columns = [d[0] for d in cursor.description]
            rows.extend(list(r) for r in cursor.fetchall())
    return {"columns": columns, "rows": rows}


def restore(
    conn: sqlite3.Connection, saved: dict[str, dict], entry_map: dict[int, int]
) -> None:
    """把快照裡已還原條目的其他原文與譯文寫回（``entry_map`` 為 原編號 → 實際編號）。

    變體與譯文都用新編號寫入（只新增、不覆蓋）；舊版快照沒有這兩張表，直接略過。
    """
    part = saved.get("entry_variant")
    if not part or not part.get("rows") or not tables_available(conn):
        return
    variant_map = _restore_variants(conn, part, entry_map)
    _restore_variant_translations(
        conn, saved.get("variant_translation") or {}, variant_map
    )
    _restore_history(conn, saved.get("variant_history") or {}, variant_map)


def _restore_history(
    conn: sqlite3.Connection, part: dict, variant_map: dict[int, int]
) -> None:
    """把操作記錄依原順序掛回對應後的變體（已存在的同一筆不重複寫）。"""
    columns = part.get("columns") or []
    if not columns or not _history_available(conn):
        return
    names = [c for c in columns if c not in ("id", "variant_id")]
    owner, old_id = columns.index("variant_id"), columns.index("id")
    for row in sorted(part["rows"], key=lambda r: r[old_id]):
        new_vid = variant_map.get(int(row[owner]))
        if new_vid is None:
            continue
        record = dict(zip(columns, row, strict=True))
        conn.execute(
            f"INSERT INTO variant_history (variant_id, {', '.join(names)}) "
            f"SELECT {_marks(len(names) + 1)} WHERE NOT EXISTS ("
            "SELECT 1 FROM variant_history "
            "WHERE variant_id=? AND batch=? AND source=? AND action=?)",
            (
                new_vid,
                *(record[c] for c in names),
                new_vid,
                record["batch"],
                record["source"],
                record["action"],
            ),
        )


def _restore_variants(
    conn: sqlite3.Connection, part: dict, entry_map: dict[int, int]
) -> dict[int, int]:
    """寫回其他原文，回傳 原變體編號 → 實際變體編號（只含已還原的條目）。"""
    columns = part["columns"]
    old_id, owner = columns.index("id"), columns.index("entry_id")
    names = [c for c in columns if c not in ("id", "entry_id")]
    variant_map: dict[int, int] = {}
    for row in part["rows"]:
        entry_id = entry_map.get(int(row[owner]))
        if entry_id is None:
            continue
        record = dict(zip(columns, row, strict=True))
        conn.execute(
            "INSERT OR IGNORE INTO entry_variant "
            f"(entry_id, {', '.join(names)}) VALUES ({_marks(len(names) + 1)})",
            (entry_id, *(record[c] for c in names)),
        )
        found = variant_id(conn, entry_id, record["en_us"])
        if found is not None:
            variant_map[int(row[old_id])] = found
    return variant_map


def _restore_variant_translations(
    conn: sqlite3.Connection, part: dict, variant_map: dict[int, int]
) -> None:
    """把其他原文的譯文掛回對應後的變體（只新增、不覆蓋）。"""
    columns = part.get("columns") or []
    if not columns:
        return
    names = [c for c in columns if c not in ("id", "variant_id")]
    owner = columns.index("variant_id")
    for row in part["rows"]:
        new_vid = variant_map.get(int(row[owner]))
        if new_vid is None:
            continue
        record = dict(zip(columns, row, strict=True))
        conn.execute(
            "INSERT OR IGNORE INTO variant_translation "
            f"(variant_id, {', '.join(names)}) VALUES ({_marks(len(names) + 1)})",
            (new_vid, *(record[c] for c in names)),
        )


def content_fingerprint(saved: dict[str, dict]) -> list[list]:
    """快照裡其他原文的「內容」（原文、來源、譯文、審核狀態），排序後回傳；沒有變體時為空串列。

    不含編號與 ``first_seen``／``last_seen``（每次重掃都會更新），所以只有內容真的變了
    指紋才會變。合併還原用它判斷保留條目有沒有在合併後被改動。
    """
    part = saved.get("entry_variant") or {}
    if not part.get("rows"):
        return []
    columns = part["columns"]
    id_i, en_i = columns.index("id"), columns.index("en_us")
    by_id = {int(row[id_i]): [row[en_i]] for row in part["rows"]}
    tpart = saved.get("variant_translation") or {}
    tcolumns = tpart.get("columns") or []
    if tcolumns:
        owner = tcolumns.index("variant_id")
        keep = [
            tcolumns.index(name)
            for name in ("source", "zh_tw", "zh_cn", "checker", "review_status")
            if name in tcolumns
        ]
        translated: dict[int, list[list]] = {}
        for row in tpart["rows"]:
            translated.setdefault(int(row[owner]), []).append([row[i] for i in keep])
        rows = [
            [by_id[vid][0], sorted(translated.get(vid, []), key=repr)] for vid in by_id
        ]
    else:
        rows = [[en, []] for (en,) in by_id.values()]
    return sorted(rows, key=repr)


def merge_into(conn: sqlite3.Connection, survivor_id: int, duplicate_id: int) -> None:
    """路徑別名合併：把被合併條目的其他原文與譯文併進保留的條目（只新增、不覆蓋）。

    與保留條目主原文相同的其他原文不搬（那是主原文）；保留條目已有的同一份其他原文只補
    它沒有的來源，同一來源的譯文不同時保留條目優先（被合併條目的那筆隨條目刪除，
    還原合併批次可以找回）。被合併條目的剩餘列隨條目一併刪除。
    """
    if not tables_available(conn):
        return
    main = conn.execute(
        "SELECT kind, en_us FROM entry WHERE id=?", (survivor_id,)
    ).fetchone()
    for vid, en_us in conn.execute(
        "SELECT id, en_us FROM entry_variant WHERE entry_id=?", (duplicate_id,)
    ).fetchall():
        if main is not None and same_original(main[0], main[1], en_us):
            continue
        target = ensure_variant(conn, survivor_id, en_us)
        conn.execute(
            "INSERT INTO variant_translation "
            "(variant_id, source, zh_tw, zh_cn, checker, review_status, "
            "created_at, updated_at, revision) "
            "SELECT ?, source, zh_tw, zh_cn, checker, review_status, "
            "created_at, updated_at, revision FROM variant_translation "
            "WHERE variant_id=? "
            # 保留條目的空字串列等於沒有譯文：用被合併條目的內容補上
            "ON CONFLICT (variant_id, source) DO UPDATE SET "
            "zh_tw=excluded.zh_tw, zh_cn=excluded.zh_cn, checker=excluded.checker, "
            "review_status=excluded.review_status, updated_at=excluded.updated_at, "
            "revision=variant_translation.revision + 1 "
            "WHERE variant_translation.zh_tw='' AND excluded.zh_tw<>''",
            (target, vid),
        )


def _untranslated_where(
    version: str, mod_ids: list[str] | None, kind: str | None
) -> tuple[str, list]:
    where = f"e.mc_version = ? AND v.en_us <> '' AND {UNTRANSLATED_SQL}"
    params: list = [version]
    if mod_ids:
        where += f" AND e.mod_id IN ({','.join('?' * len(mod_ids))})"
        params += list(mod_ids)
    if kind:
        where += " AND e.kind = ?"
        params.append(kind)
    return where, params


def untranslated_rows(
    conn: sqlite3.Connection,
    version: str,
    mod_ids: list[str] | None = None,
    kind: str | None = None,
) -> list[tuple[int, int, str, str, str, str]]:
    """沒有譯文的其他原文 ``(變體編號, 條目編號, 類型, 模組, 鍵值, 這份原文)``。

    順序與未翻譯條目相同（類型、模組、鍵值，同條目的其他原文依編號）。SQL 不排序：變體驅動、
    以條目主鍵探查，排序在記憶體做（排序量是這個範圍的其他原文數，通常遠小於條目數）。
    沒有變體表（舊 schema 唯讀開啟）回傳空串列。
    """
    if not tables_available(conn):
        return []
    where, params = _untranslated_where(version, mod_ids, kind)
    rows = conn.execute(
        "SELECT v.id, e.id, e.kind, e.mod_id, e.key, v.en_us "
        "FROM entry_variant v CROSS JOIN entry e ON e.id = v.entry_id "
        f"WHERE {where}",
        params,
    ).fetchall()
    return sorted(rows, key=lambda r: (r[2], r[3], r[4], r[0]))


def totals(conn: sqlite3.Connection) -> tuple[int, int]:
    """全部版本的 ``(其他原文份數, 其中沒有譯文的份數)``。

    刪除條目時其他原文一併刪除（外鍵），所以不必連接 ``entry``。
    """
    if not tables_available(conn):
        return 0, 0
    total = conn.execute("SELECT COUNT(*) FROM entry_variant").fetchone()[0]
    untranslated = conn.execute(
        f"SELECT COUNT(*) FROM entry_variant v WHERE {UNTRANSLATED_SQL}"
    ).fetchone()[0]
    return int(total), int(untranslated)


def count_untranslated(
    conn: sqlite3.Connection,
    version: str,
    mod_ids: list[str] | None = None,
    kind: str | None = None,
) -> int:
    """沒有譯文的其他原文筆數（範圍與 ``untranslated_rows`` 相同）。"""
    if not tables_available(conn):
        return 0
    where, params = _untranslated_where(version, mod_ids, kind)
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM entry_variant v "
            f"CROSS JOIN entry e ON e.id = v.entry_id WHERE {where}",
            params,
        ).fetchone()[0]
    )
