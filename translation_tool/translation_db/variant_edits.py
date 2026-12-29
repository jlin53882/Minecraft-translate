"""其他原文（變體）的人工操作：儲存、審核、解除審核、還原、刪除，以及記錄與建議。

``variants`` 負責掃描與 AI 寫回（只新增、不覆蓋）；本模組負責使用者明確按下的改寫，
每次改寫都記一筆 ``variant_history``。所有寫入都比對畫面上的原文身分（``VariantTarget``；
刪除後的變體編號會被新的變體重用，只認編號會寫到別的原文上），儲存與審核另外比對看到的
生效譯文（``ExpectedState``），資料已變動時拒絕寫入。

每個來源只能還原「最新一筆尚未還原的操作」，而且該來源的譯文與審核狀態必須仍是那筆
記錄寫入的結果，所以只能由新到舊逐步往回退。原本沒有譯文的
列還原成空字串（空字串等於沒有譯文），不刪除列，修訂序號因此只增不減。
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from dataclasses import dataclass

from translation_tool.translation_db.change_tracker import SEQ_KEY
from translation_tool.translation_db.content_identity import same_text_kinds
from translation_tool.translation_db.schema import SRC_MANUAL
from translation_tool.translation_db.variants import UNTRANSLATED_SQL, variant_id

ACTION_MANUAL = "manual"
ACTION_ADOPT = "adopt"
ACTION_REVIEW = "review"
ACTION_UNREVIEW = "review_unmark"
ACTION_REVIEW_CLEAR = "review_clear"  # 人工儲存時，其他來源的已審核標記退回
ACTION_REVERT = "revert"
_REVERT_BATCH_PREFIX = "revert:"  # 還原記錄的批次：前綴加上被還原的批次
REVERTIBLE_ACTIONS = frozenset(
    {ACTION_MANUAL, ACTION_ADOPT, ACTION_REVIEW, ACTION_UNREVIEW}
)

REVIEWED = "reviewed"
UNREVIEWED = "unreviewed"
SUGGESTION_LIMIT = 50
STALE_MESSAGE = "這份原文的譯文已被其他操作更新，請重新整理後再試"
GONE_MESSAGE = "這份原文已不存在，請重新整理後再試"


@dataclass(frozen=True)
class VariantTarget:
    """要改寫的是哪一份其他原文：編號加上它所屬條目的鍵值身分與原文。"""

    variant_id: int
    mc_version: str
    kind: str
    mod_id: str
    key: str
    en_us: str


@dataclass(frozen=True)
class ExpectedState:
    """畫面上看到的生效譯文；沒有任何譯文時全部為 None／空字串。"""

    source: int | None = None
    zh_tw: str = ""
    review_status: str | None = None


@dataclass(frozen=True)
class SaveOutcome:
    """儲存結果：``changed`` 是否有寫入；``effective`` 儲存的文字是否成為生效譯文。"""

    changed: bool
    effective: bool


@dataclass(frozen=True)
class VariantHistoryRow:
    id: int
    batch: str
    at: str
    actor: str
    action: str
    source: int
    old_zh_tw: str
    new_zh_tw: str


@dataclass(frozen=True)
class VariantSuggestion:
    """一個可套用的參考譯文。``origin``：``main`` 條目主原文的譯文（原文不同）、
    ``entry`` 原文相同的其他條目、``variant`` 原文相同的其他原文。"""

    origin: str
    zh_tw: str
    source: int | None
    review_status: str | None
    mc_version: str
    mod_id: str
    key: str
    kind: str


@dataclass(frozen=True)
class _Row:
    source: int
    zh_tw: str
    checker: str
    review_status: str | None


def _rows(conn: sqlite3.Connection, vid: int) -> dict[int, _Row]:
    return {
        int(r[0]): _Row(int(r[0]), r[1], r[2], r[3])
        for r in conn.execute(
            "SELECT source, zh_tw, checker, review_status FROM variant_translation "
            "WHERE variant_id=?",
            (vid,),
        )
    }


def effective_state(
    conn: sqlite3.Connection, vid: int, group_expr: str, rank_expr: str
) -> ExpectedState:
    """這份其他原文目前生效的譯文（沒有譯文回傳空狀態）。"""
    found = conn.execute(
        f"SELECT t.source, t.zh_tw, t.review_status, {group_expr}, {rank_expr} "
        "FROM variant_translation t WHERE t.variant_id=? AND t.zh_tw <> ''",
        (vid,),
    ).fetchall()
    if not found:
        return ExpectedState()
    source, zh_tw, status, _group, _rank = min(found, key=lambda r: (r[3], r[4]))
    return ExpectedState(int(source), zh_tw, status)


def _require_target(conn: sqlite3.Connection, target: VariantTarget) -> None:
    """編號上仍是畫面看到的那份原文，否則拒絕。"""
    found = conn.execute(
        "SELECT 1 FROM entry_variant v CROSS JOIN entry e ON e.id = v.entry_id "
        "WHERE v.id=? AND v.en_us=? AND e.mc_version=? AND e.kind=? "
        "AND e.mod_id=? AND e.key=?",
        (
            target.variant_id,
            target.en_us,
            target.mc_version,
            target.kind,
            target.mod_id,
            target.key,
        ),
    ).fetchone()
    if found is None:
        raise ValueError(GONE_MESSAGE)


def _require_current(
    conn: sqlite3.Connection,
    target: VariantTarget,
    expected: ExpectedState,
    group_expr: str,
    rank_expr: str,
) -> None:
    _require_target(conn, target)
    if effective_state(conn, target.variant_id, group_expr, rank_expr) != expected:
        raise ValueError(STALE_MESSAGE)


def _write_row(
    conn: sqlite3.Connection,
    vid: int,
    before: _Row | None,
    after: _Row,
    *,
    action: str,
    batch: str,
    actor: str,
) -> None:
    """寫入一個來源的譯文列並記一筆記錄。"""
    conn.execute(
        "INSERT INTO variant_translation "
        "(variant_id, source, zh_tw, checker, review_status) VALUES (?,?,?,?,?) "
        "ON CONFLICT (variant_id, source) DO UPDATE SET zh_tw=excluded.zh_tw, "
        "checker=excluded.checker, review_status=excluded.review_status, "
        "updated_at=CURRENT_TIMESTAMP, revision=variant_translation.revision + 1",
        (vid, after.source, after.zh_tw, after.checker, after.review_status),
    )
    conn.execute(
        "INSERT INTO variant_history (variant_id, batch, actor, action, source, "
        "old_zh_tw, old_checker, old_review_status, new_zh_tw, new_checker, "
        "new_review_status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            vid,
            batch,
            actor,
            action,
            after.source,
            before.zh_tw if before else "",
            before.checker if before else "",
            before.review_status if before else None,
            after.zh_tw,
            after.checker,
            after.review_status,
        ),
    )


def save(
    conn: sqlite3.Connection,
    target: VariantTarget,
    text: str,
    expected: ExpectedState,
    group_expr: str,
    rank_expr: str,
    rank_of,
    *,
    actor: str = "",
) -> SaveOutcome:
    """把 ``text`` 存成這份原文的人工譯文（未審核）。

    生效中的人工譯文文字未變時不寫入（保留審核狀態）。其他來源「已審核且文字不同」的
    列會讓新的人工譯文無法生效時一併退回未審核；有排在人工之前的來源時退回也換不到
    生效，所以不動。``rank_of(source)`` 回傳來源名次（數字小者優先）。
    """
    if not text.strip():
        raise ValueError("譯文不可為空，未儲存")
    _require_current(conn, target, expected, group_expr, rank_expr)
    vid = target.variant_id
    if expected.source == SRC_MANUAL and expected.zh_tw == text:
        return SaveOutcome(False, True)
    rows = _rows(conn, vid)
    manual = rows.get(SRC_MANUAL)
    batch = uuid.uuid4().hex
    changed = manual is None or manual.zh_tw != text
    if changed:
        _write_row(
            conn,
            vid,
            manual,
            _Row(SRC_MANUAL, text, "", UNREVIEWED),
            action=ACTION_MANUAL,
            batch=batch,
            actor=actor,
        )
    others = [r for r in rows.values() if r.source != SRC_MANUAL and r.zh_tw]
    outranked = any(
        r.zh_tw != text and rank_of(r.source) < rank_of(SRC_MANUAL) for r in others
    )
    for row in [] if outranked else others:
        if row.zh_tw == text or not _reviewed_like(row):
            continue
        _write_row(
            conn,
            vid,
            row,
            _Row(row.source, row.zh_tw, row.checker, UNREVIEWED),
            action=ACTION_REVIEW_CLEAR if changed else ACTION_MANUAL,
            batch=batch,
            actor=actor,
        )
        changed = True
    now = effective_state(conn, vid, group_expr, rank_expr)
    return SaveOutcome(changed, now.zh_tw == text)


def adopt(
    conn: sqlite3.Connection, entry_id: int, en_us: str, zh_tw: str, *, actor: str = ""
) -> bool:
    """把譯文寫成條目某份既有其他原文的人工譯文（未審核；不覆蓋有內容的譯文）。

    該其他原文不存在、或人工來源已有譯文時回傳 False。
    """
    vid = variant_id(conn, entry_id, en_us)
    if vid is None:
        return False
    manual = _rows(conn, vid).get(SRC_MANUAL)
    if manual is not None and manual.zh_tw:
        return False
    _write_row(
        conn,
        vid,
        manual,
        _Row(SRC_MANUAL, zh_tw, "", UNREVIEWED),
        action=ACTION_ADOPT,
        batch=uuid.uuid4().hex,
        actor=actor,
    )
    return True


def _reviewed_like(row: _Row) -> bool:
    return row.review_status == REVIEWED or (
        bool(row.checker) and row.review_status != UNREVIEWED
    )


def set_review(
    conn: sqlite3.Connection,
    target: VariantTarget,
    reviewed: bool,
    expected: ExpectedState,
    group_expr: str,
    rank_expr: str,
    *,
    actor: str = "",
) -> None:
    """審核（或解除審核）目前生效譯文；文字與來源不變。"""
    _require_current(conn, target, expected, group_expr, rank_expr)
    vid = target.variant_id
    if expected.source is None:
        raise ValueError("沒有可審核的譯文，請先輸入並儲存")
    row = _rows(conn, vid)[expected.source]
    if reviewed == _reviewed_like(row):
        raise ValueError("這份譯文已經審核過" if reviewed else "這份譯文尚未審核")
    _write_row(
        conn,
        vid,
        row,
        _Row(
            row.source,
            row.zh_tw,
            row.checker,
            REVIEWED if reviewed else UNREVIEWED,
        ),
        action=ACTION_REVIEW if reviewed else ACTION_UNREVIEW,
        batch=uuid.uuid4().hex,
        actor=actor,
    )


def revert(
    conn: sqlite3.Connection,
    target: VariantTarget,
    seen: VariantHistoryRow,
    state: str,
    *,
    actor: str = "",
) -> int:
    """還原一次操作（同一批次的列一起還原），回傳還原的列數。

    ``seen`` 是畫面上的那筆記錄，``state`` 是當時的 ``state_digest``；編號會被重複使用，
    內容也可能改過又改回來，所以兩者都要相同。只接受目前可還原的記錄（見 ``revertible_ids``）；
    連帶退回審核標記的列之後被改過時整批不還原。
    """
    _require_target(conn, target)
    vid = target.variant_id
    records = history(conn, vid)
    if seen not in records or seen.action not in REVERTIBLE_ACTIONS:
        raise ValueError("這筆記錄無法還原，或已經和畫面上的不同")
    if state_digest(conn, vid) != state:
        raise ValueError("這份原文的譯文或記錄已經和畫面上的不同，沒有還原。請重新整理")
    batch = seen.batch
    if seen.id not in revertible_ids(conn, vid, records):
        raise ValueError("這份譯文之後又有變更，或同一次操作的記錄不完整，無法還原")
    entries = conn.execute(
        "SELECT id, source, old_zh_tw, old_checker, old_review_status, "
        "new_zh_tw, new_checker, new_review_status FROM variant_history "
        "WHERE variant_id=? AND batch=?",
        (vid, batch),
    ).fetchall()
    current = _rows(conn, vid)
    done = 0
    for entry in sorted(entries, key=lambda r: r[0], reverse=True):
        source = int(entry[1])
        row = current.get(source)
        if row != _Row(source, entry[5], entry[6], entry[7]):
            raise ValueError("同一次操作改過的其他來源之後又有變更，所以沒有還原")
        _write_row(
            conn,
            vid,
            row,
            _Row(source, entry[2], entry[3], entry[4]),
            action=ACTION_REVERT,
            batch=_REVERT_BATCH_PREFIX + batch,
            actor=actor,
        )
        done += 1
    return done


def delete(conn: sqlite3.Connection, target: VariantTarget) -> None:
    """刪除一份其他原文，連同它的譯文與記錄（外鍵連鎖刪除）。"""
    _require_target(conn, target)
    conn.execute("DELETE FROM entry_variant WHERE id=?", (target.variant_id,))


def history(conn: sqlite3.Connection, vid: int) -> list[VariantHistoryRow]:
    """這份原文的操作記錄，新的在前；舊版 schema（沒有記錄表）回傳空串列。"""
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='variant_history'"
        ).fetchone()
        is None
    ):
        return []
    return [
        VariantHistoryRow(*row)
        for row in conn.execute(
            "SELECT id, batch, at, actor, action, source, old_zh_tw, new_zh_tw "
            "FROM variant_history WHERE variant_id=? ORDER BY id DESC",
            (vid,),
        )
    ]


def suggestions(
    conn: sqlite3.Connection, vid: int, group_expr: str, rank_expr: str
) -> list[VariantSuggestion]:
    """可套用到這份原文的參考譯文：條目主原文的譯文、原文相同的條目與其他原文。

    相同原文只比對可互通的類型（``same_text_kinds``），沒有譯文的不列；
    條目與其他原文各最多 ``SUGGESTION_LIMIT`` 筆。
    """
    own = conn.execute(
        "SELECT v.en_us, e.id, e.kind, e.mc_version, e.mod_id, e.key, f.zh_tw, "
        "f.source, f.review_status FROM entry_variant v "
        "CROSS JOIN entry e ON e.id = v.entry_id "
        "LEFT JOIN effective f ON f.entry_id = e.id WHERE v.id=?",
        (vid,),
    ).fetchone()
    if own is None:
        return []
    en_us, entry_id, kind = own[0], own[1], own[2]
    found: list[VariantSuggestion] = []
    if own[6]:
        found.append(VariantSuggestion("main", own[6], own[7], own[8], *own[3:6], kind))
    kinds = same_text_kinds(kind)
    marks = ",".join("?" * len(kinds))
    found.extend(
        VariantSuggestion("entry", *row)
        for row in conn.execute(
            "SELECT f.zh_tw, f.source, f.review_status, e.mc_version, e.mod_id, "
            "e.key, e.kind FROM entry e "
            "CROSS JOIN effective f ON f.entry_id = e.id "
            f"WHERE e.en_us=? AND e.kind IN ({marks}) AND e.id<>? AND f.zh_tw<>'' "
            "LIMIT ?",
            (en_us, *kinds, entry_id, SUGGESTION_LIMIT),
        )
    )
    others = conn.execute(
        "SELECT v.id, e.mc_version, e.mod_id, e.key, e.kind FROM entry_variant v "
        "CROSS JOIN entry e ON e.id = v.entry_id "
        # 先排除沒有譯文的再取上限，否則它們會把有譯文的擠掉
        f"WHERE v.en_us=? AND v.id<>? AND e.kind IN ({marks}) "
        f"AND NOT {UNTRANSLATED_SQL} LIMIT ?",
        (en_us, vid, *kinds, SUGGESTION_LIMIT),
    ).fetchall()
    for other_id, version, mod_id, key, other_kind in others:
        state = effective_state(conn, other_id, group_expr, rank_expr)
        if state.zh_tw:
            found.append(
                VariantSuggestion(
                    "variant",
                    state.zh_tw,
                    state.source,
                    state.review_status,
                    version,
                    mod_id,
                    key,
                    other_kind,
                )
            )
    return found


def state_digest(conn: sqlite3.Connection, vid: int) -> str:
    """這份原文所有譯文（含修訂序號）與記錄的摘要；任何一列寫入過就會不同。

    外部 SQL 直接改寫不會遞增修訂序號，改了又改回來時內容完全相同，所以一併納入
    外部寫入序號（見 ``change_tracker``）；其他位置的外部寫入也會讓憑據失效，重新整理即可。
    """
    digest = hashlib.sha256()
    seq = conn.execute("SELECT value FROM meta WHERE key=?", (SEQ_KEY,)).fetchone()
    digest.update(repr(seq).encode())
    for table in ("variant_translation", "variant_history"):
        for row in conn.execute(
            f"SELECT * FROM {table} WHERE variant_id=? ORDER BY id", (vid,)
        ):
            digest.update(repr((table, row)).encode("utf-8", "surrogatepass"))
    return digest.hexdigest()


_ARCHIVED_FIELDS = (
    "batch, at, action, source, old_zh_tw, old_checker, old_review_status, "
    "new_zh_tw, new_checker, new_review_status"
)


def _archived_batches(conn: sqlite3.Connection, vid: int) -> set[str]:
    """這份原文有哪些批次的部分記錄移到封存，而且沒有放回來。"""
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='variant_history_archive'"
        ).fetchone()
        is None
    ):
        return set()
    archived = conn.execute(
        f"SELECT {_ARCHIVED_FIELDS} FROM variant_history_archive "
        "WHERE (kind, mc_version, mod_id, key, variant_en_us) = ("
        "SELECT e.kind, e.mc_version, e.mod_id, e.key, v.en_us "
        "FROM entry_variant v JOIN entry e ON e.id=v.entry_id WHERE v.id=?)",
        (vid,),
    )
    live = conn.execute(
        f"SELECT {_ARCHIVED_FIELDS} FROM variant_history WHERE variant_id=?", (vid,)
    )
    return {row[0] for row in set(archived) - set(live)}


def revertible_ids(
    conn: sqlite3.Connection, vid: int, rows: list[VariantHistoryRow]
) -> set[int]:
    """目前可以還原的記錄編號；``rows`` 是 ``history`` 的結果（新的在前）。

    同一批次的每一列（含連帶退回的審核標記）都要是該來源最新一筆尚未還原的操作，
    而且該來源的內容仍是它寫入的結果才算；部分記錄已移到封存的批次不算。
    """
    reverted = {
        r.batch.removeprefix(_REVERT_BATCH_PREFIX)
        for r in rows
        if r.action == ACTION_REVERT
    }
    newest: dict[int, int] = {}
    superseded = _archived_batches(conn, vid)
    for r in rows:
        if r.action == ACTION_REVERT or r.batch in reverted:
            continue
        if newest.setdefault(r.source, r.id) != r.id:
            superseded.add(r.batch)
    latest = [
        r.id
        for r in rows
        if r.id == newest.get(r.source)
        and r.action in REVERTIBLE_ACTIONS
        and r.batch not in superseded
    ]
    if not latest:
        return set()
    current = _rows(conn, vid)
    marks = ",".join("?" * len(latest))
    return {
        int(r[0])
        for r in conn.execute(
            "SELECT id, source, new_zh_tw, new_checker, new_review_status "
            f"FROM variant_history WHERE id IN ({marks})",
            latest,
        )
        if current.get(int(r[1])) == _Row(int(r[1]), r[2], r[3], r[4])
    }


__all__ = [
    "REVERTIBLE_ACTIONS",
    "ExpectedState",
    "SaveOutcome",
    "VariantHistoryRow",
    "VariantSuggestion",
    "VariantTarget",
    "adopt",
    "delete",
    "effective_state",
    "history",
    "revert",
    "revertible_ids",
    "save",
    "set_review",
    "state_digest",
    "suggestions",
]
