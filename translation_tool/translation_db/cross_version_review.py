"""跨版本已審核譯文沿用與版本差異審核。

「內容相同」＝類型、模組、鍵值、原文都相同且來源語系相容的條目。其他版本若已有
**已審核**的生效譯文，目標版本的條目就可以沿用，或列出差異讓使用者決定。

- :func:`reuse_reviewed` 供匯入後自動沿用：只處理這次匯入實際新增或新增譯文的條目
  （由匯入交易回報的條目編號），參考譯文彼此不一致（衝突）、目標已審核者一律不動。
- :func:`list_differences` 供「版本差異審核」：回傳目標版本與參考版本的差異與衝突，
  分段讀取並在段與段之間釋放資料庫鎖，可中途取消。
- :func:`apply_references` 供使用者逐筆或批次套用參考譯文；套用時在同一個交易內重新
  確認譯文、來源、審核狀態與 revision，任何一項與畫面所見不同都略過。

寫入規則：目標尚未審核時，一律另寫一列 ``SRC_CROSS_VERSION``（已審核列贏過未審核列，
目標原本的譯文與來源完整保留）；目標已經是已審核時，才改寫目標目前生效的那一列
（使用者明確選擇覆蓋）。寫入沿用審核流程的歷史格式（``action='review'``），因此
``TranslationDB.revert`` 可以整批還原。這裡不新增資料表或欄位，查詢沿用
``idx_entry_content``。

KubeJS 語系條目的原文常是整合包自帶的非英文翻譯（見 :mod:`.jar_english`）。沒有原文相同的參考、
但同一個命名空間與鍵值在 jar 的英文原文兩邊相同時，參考只留這些版本並標為 ``jar_english_same``
（這時不要求來源語系相容與原文相似）：匯入後照「原文相同」的規則自動沿用，版本差異審核也標示出來
供整批套用。
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from typing import TYPE_CHECKING

from .content_identity import (
    PACK_KINDS,
    content_key_sql,
    content_mod_sql,
    content_mod_value,
    content_table_sql,
    loose_text,
    other_version_sql,
    pack_label,
    pack_scope_of,
)
from .jar_english import jar_english, same_jar_english
from .quality import translation_issues
from .query_interrupt import QueryCancelled
from .schema import (
    KIND_KUBEJS_LANG,
    SAME_TEXT_CHECKER,
    SRC_CROSS_VERSION,
    SRC_MANUAL,
)
from .sql_helpers import (
    effective_review_sql,
    source_locale_match_sql,
    source_locale_sql,
)

if TYPE_CHECKING:
    import sqlite3

    from .repository import TranslationDB

# 「已審核」沿用全庫共用的定義（``effective_review_sql``）：舊資料的人工譯文
# （``legacy_unknown``）畫面同樣顯示「人工已審核」，批量審核與解除審核也都視為已審核。
_REVIEWED_STATES = ("reviewed", "legacy_unknown")
REFERENCE_LATEST = ""  # 參考版本＝該條目最近一次被審核的版本
_REVIEW_ACTION = "review"
_NOTE_PREFIX = "跨版本沿用自 "
_JAR_NOTE_PREFIX = "依 jar 英文相同，跨版本沿用自 "
_ID_CHUNK = 500  # 一次處理的目標條目數：控制單次查詢大小，也是取消與釋放鎖的間隔


@dataclass(frozen=True)
class VersionRef:
    """某個版本中，內容相同條目的已審核生效譯文。"""

    entry_id: int
    version: str
    zh_tw: str
    source: int
    checker: str
    reviewed_at: str  # 最後一次審核事件的時間；沒有審核歷史時退回譯文列的更新時間
    revision: int = 0
    review_seq: int = 0  # 最後一次審核事件的歷史編號；同一秒內的先後以它為準
    mod_id: str = ""  # 參考條目的模組識別（KubeJS／FTB 可能與目標的整合包身分不同）
    en_us: str = ""  # 參考條目的原文（原文不同的參考要顯示給使用者對照）


@dataclass(frozen=True)
class CrossVersionRow:
    """目標版本的一個條目與其他版本的已審核參考譯文。"""

    entry_id: int
    kind: str
    mod_id: str
    key: str
    en_us: str
    target_zh_tw: str
    target_source: int | None
    target_reviewed: bool
    refs: tuple[VersionRef, ...]
    target_revision: int | None = None
    source_changed: bool = False  # 參考的原文與目標不同（不只差大小寫或空白）：不自動沿用，由人工確認後套用
    # 原文不同，但 jar 英文原文相同（只有 KubeJS 語系）：``refs`` 只留這些參考，可自動沿用
    jar_english_same: bool = False

    @property
    def conflict(self) -> bool:
        """各版本的已審核譯文不一致。"""
        return len({ref.zh_tw for ref in self.refs}) > 1

    @property
    def reference(self) -> VersionRef:
        """預設參考：最近一次被審核的版本（同一秒內以歷史編號、再以版本字串決定）。"""
        return max(self.refs, key=_ref_order)

    @property
    def differs(self) -> bool:
        return any(ref.zh_tw != self.target_zh_tw for ref in self.refs)


SOURCE_SIMILARITY = (
    0.6  # 原文不同的參考，與目標原文至少這麼相似才列出（避免鍵值相同但內容無關的條目）
)
_SIMILARITY_CHARS = 2000


def similar_source(a: str, b: str) -> bool:
    """兩段原文夠相似，值得讓使用者判斷譯文是否仍適用（例如改措辭、補字、改大小寫）。"""
    left, right = loose_text(a)[:_SIMILARITY_CHARS], loose_text(b)[:_SIMILARITY_CHARS]
    if not left or not right:
        return False
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    # ratio() 是 O(n²)；先用便宜的上界排除明顯不相似的（結果與直接算 ratio 相同）
    return (
        matcher.real_quick_ratio() >= SOURCE_SIMILARITY
        and matcher.quick_ratio() >= SOURCE_SIMILARITY
        and matcher.ratio() >= SOURCE_SIMILARITY
    )


def _ref_order(ref: VersionRef) -> tuple[str, int, str]:
    return (ref.reviewed_at, ref.review_seq, ref.version)


@dataclass(frozen=True)
class ApplyItem:
    """套用一筆參考譯文；``expected_*`` 是畫面所見的狀態，任何一項不同就不寫入。"""

    entry_id: int
    ref_version: str
    ref_entry_id: int  # 同一版本可能有多個整合包身分的參考，以條目編號區分
    expected_target_zh_tw: str
    expected_ref_zh_tw: str
    expected_target_source: int | None
    expected_target_reviewed: bool
    expected_target_revision: int | None
    expected_ref_revision: int
    # 參考譯文的特殊字元與目標原文不一致時，使用者已明確確認仍要套用
    confirmed_quality: bool = False

    @classmethod
    def from_row(
        cls,
        row: CrossVersionRow,
        ref: VersionRef,
        *,
        confirmed_quality: bool = False,
    ) -> ApplyItem:
        """以畫面上的一列與選定的參考建立套用項目。"""
        return cls(
            row.entry_id,
            ref.version,
            ref.entry_id,
            row.target_zh_tw,
            ref.zh_tw,
            row.target_source,
            row.target_reviewed,
            row.target_revision,
            ref.revision,
            confirmed_quality,
        )


@dataclass
class ReuseResult:
    """自動沿用或批次套用的結果。"""

    applied: int = 0
    skipped_reviewed: int = 0  # 目標已有人工審核的不同譯文，保留不動
    conflicts: int = 0  # 各版本已審核譯文不一致，只列出不處理
    source_changed: int = (
        0  # 其他版本的原文不同（不只差大小寫或空白），只列出不自動沿用
    )
    jar_english: int = 0  # ``applied`` 之中，原文不同但 jar 英文相同而沿用的筆數
    stale: int = 0  # 套用時畫面資料已過期而略過
    quality_blocked: int = (
        0  # 參考譯文的特殊字元與目標原文不一致，未寫入（逐筆套用可明確確認）
    )
    history_id: int | None = None  # 任一筆歷史編號，可傳給 ``TranslationDB.revert``
    entry_ids: list[int] = field(default_factory=list)


def _scope_sql(
    entry_ids: Sequence[int] | None,
    mod_ids: Sequence[str] | None,
    kinds: Sequence[str] | None,
) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if entry_ids is not None:
        clauses.append(f"e.id IN ({','.join('?' * len(entry_ids))})")
        params += [int(i) for i in entry_ids]
    if mod_ids:
        clauses.append(f"e.mod_id IN ({','.join('?' * len(mod_ids))})")
        params += list(mod_ids)
    if kinds:
        clauses.append(f"e.kind IN ({','.join('?' * len(kinds))})")
        params += list(kinds)
    return "".join(f" AND {c}" for c in clauses), params


def _pack_sql(
    ref_pack: str, target_pack: str, *, target_alias: str = "e", ref_alias: str = "e2"
) -> tuple[str, list[object]]:
    """把整合包資料夾篩選提前到 SQL：只是必要條件（粗篩），精確比對仍由 ``pack_label`` 負責。

    ``pack_label`` 只有 KubeJS／FTB 的識別 ``命名空間@資料夾@路徑雜湊`` 會非空，所以指定整合包時
    其他類型的條目必然不符；先在 SQL 排除，目標版本的一般模組條目就不必逐筆去找參考。
    """
    kinds = ",".join(f"'{k}'" for k in PACK_KINDS)
    clauses: list[str] = []
    params: list[object] = []
    for alias, pack in ((target_alias, target_pack), (ref_alias, ref_pack)):
        if pack:
            clauses.append(
                f" AND {alias}.kind IN ({kinds}) AND instr({alias}.mod_id, ?) > 0"
            )
            params.append(f"@{pack}@")
    return "".join(clauses), params


def _fetch_rows(
    conn: sqlite3.Connection,
    version: str,
    *,
    ref_version: str,
    entry_ids: Sequence[int] | None,
    mod_ids: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
    ref_pack: str = "",
    target_pack: str = "",
) -> list[CrossVersionRow]:
    """讀取指定目標條目（或整個版本）與其他版本已審核譯文的對照。

    「內容相同」用 ``content_identity.same_content_sql``（KubeJS／FTB 只看命名空間），
    走 ``idx_entry_content_ns``。``ref_pack`` 非空時，KubeJS／FTB 的參考只取該整合包資料夾
    （同一個遊戲版本有多個整合包版本時用來指定其中一個）。
    """
    scope, params = _scope_sql(entry_ids, mod_ids, kinds)
    pack_scope, pack_params = _pack_sql(ref_pack, target_pack)
    ref_clause = " AND e2.mc_version = ?" if ref_version else ""
    sql = (
        "SELECT e.id, e.kind, e.mod_id, e.key, e.en_us, "
        f"ft.zh_tw, ft.source, {effective_review_sql('ft', True)}, tt.revision, "
        "e2.id, e2.mc_version, fr.zh_tw, fr.source, fr.checker, "
        "COALESCE(hh.at, tr.updated_at, ''), COALESCE(tr.revision, 0), "
        "COALESCE(hh.id, 0), e2.mod_id, e2.en_us "
        "FROM entry e "
        "LEFT JOIN effective ft ON ft.entry_id = e.id "
        "LEFT JOIN translation tt ON tt.entry_id = e.id AND tt.source = ft.source "
        f"JOIN {content_table_sql(conn, 'e2')} ON e2.kind = e.kind "
        f"AND {content_mod_sql('e2')} = {content_mod_sql('e')} "
        f"AND {content_key_sql('e2')} = {content_key_sql('e')} "
        f"AND {other_version_sql('e', 'e2')} "
        f"AND {source_locale_match_sql('e', 'e2')}{ref_clause} "
        "JOIN effective fr ON fr.entry_id = e2.id "
        f"AND {effective_review_sql('fr', True)} IN ('reviewed','legacy_unknown') "
        "AND fr.zh_tw <> '' "
        "LEFT JOIN translation tr ON tr.entry_id = e2.id AND tr.source = fr.source "
        "LEFT JOIN history hh ON hh.id = (SELECT MAX(h.id) FROM history h "
        f"WHERE h.entry_id = e2.id AND h.action = '{_REVIEW_ACTION}') "
        f"WHERE e.mc_version = ? AND e.en_us <> ''{scope}{pack_scope}"
    )
    args: list[object] = [
        *([ref_version] if ref_version else []),
        version,
        *params,
        *pack_params,
    ]
    return _build_rows(
        conn.execute(sql, args),
        ref_pack=ref_pack,
        target_pack=target_pack,
    )


def _matches_packs(row: Sequence, ref_pack: str, target_pack: str) -> bool:
    """精確的整合包資料夾比對（SQL 的 ``instr`` 只是粗篩，資料夾名稱含 ``@`` 時會多放行）。"""
    if ref_pack and pack_label(row[1], row[17]) != ref_pack:
        return False
    return not (target_pack and pack_label(row[1], row[2]) != target_pack)


def _ref_from_raw(row: Sequence) -> VersionRef:
    """查詢結果一列中的參考欄位（第 9～18 欄，順序見 :func:`_build_rows`）。"""
    return VersionRef(
        int(row[9]),
        row[10],
        row[11],
        int(row[12]),
        row[13],
        row[14],
        int(row[15]),
        int(row[16]),
        row[17],
        row[18],
    )


def _build_rows(
    raw: Iterable[Sequence],
    *,
    ref_pack: str,
    target_pack: str,
) -> list[CrossVersionRow]:
    """把「目標條目＋已審核、語系相容的參考」查詢結果整理成每個目標條目一列。

    ``raw`` 的欄位順序：目標（編號、類型、模組、鍵值、原文、譯文、來源、審核狀態、revision）、
    參考（編號、版本、譯文、來源、審核者、審核時間、revision、歷史編號、模組、原文）。
    """
    grouped: dict[int, list[VersionRef]] = {}
    heads: dict[int, tuple] = {}
    for row in raw:
        if not _matches_packs(row, ref_pack, target_pack):
            continue
        eid = int(row[0])
        heads.setdefault(eid, (row[1:5], row[5], row[6], row[7], row[8]))
        grouped.setdefault(eid, []).append(_ref_from_raw(row))
    out = []
    for eid in sorted(grouped):
        (kind, mod_id, key, en_us), tw, source, status, revision = heads[eid]
        refs = grouped[eid]
        # 原文相同（或只差大小寫、空白）的參考才算相同內容；一個都沒有時，列出原文不同的參考
        # 讓使用者逐筆判斷（原作者可能只是改了措辭，也可能改了意思）
        same = [r for r in refs if _same_source(r.en_us, en_us)]
        changed = not same
        if changed:
            refs = [r for r in refs if similar_source(r.en_us, en_us)]
            if not refs:
                continue
        else:
            refs = same
        out.append(
            CrossVersionRow(
                eid,
                kind,
                mod_id,
                key,
                en_us,
                tw or "",
                None if source is None else int(source),
                status in _REVIEWED_STATES,
                tuple(sorted(refs, key=_ref_order)),
                None if revision is None else int(revision),
                changed,
            )
        )
    return out


def _target_ids(
    db: TranslationDB,
    version: str,
    *,
    mod_ids: Sequence[str] | None,
    kinds: Sequence[str] | None,
    target_pack: str,
) -> list[int]:
    """依條目編號列出要比對的目標條目（一次短查詢，只在這次查詢期間持有鎖）。

    ``idx_entry_version`` 以 ``(mc_version, rowid)`` 排序，所以 ``ORDER BY id`` 不需要臨時排序。
    先取得全部編號才能回報「已比對 N / 總數」；之後每段之間釋放鎖並檢查是否取消。
    """
    scope, params = _scope_sql(None, mod_ids, kinds)
    pack_scope, pack_params = _pack_sql("", target_pack)
    with db._lock:
        return [
            int(row[0])
            for row in db._conn.execute(
                "SELECT e.id FROM entry e WHERE e.mc_version = ? "
                f"AND e.en_us <> ''{scope}{pack_scope} ORDER BY e.id",
                (version, *params, *pack_params),
            )
        ]


def list_differences(
    db: TranslationDB,
    version: str,
    *,
    ref_version: str = REFERENCE_LATEST,
    mod_ids: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
    cancel: Callable[[], bool] | None = None,
    ref_pack: str = "",
    target_pack: str = "",
) -> list[CrossVersionRow]:
    """目標版本與已審核參考譯文有差異（或各版本衝突）的條目。

    ``ref_version`` 空字串＝每個條目取自己最近一次被審核的版本；指定版本時只比較該版本，
    ``ref_pack`` 再指定其中的整合包資料夾（KubeJS／FTB）；``target_pack`` 非空時目標也只取該整合包資料夾的條目。
    分段讀取（每段 ``_ID_CHUNK`` 個目標條目），段與段之間釋放資料庫鎖；``cancel`` 回傳
    True 時拋出 :class:`QueryCancelled`。結果只保留有差異的列，記憶體與差異筆數成正比。
    需要同時取得「為什麼沒列出」的說明時用 :func:`scan_differences`，只做一次比對。
    """
    return scan_differences(
        db,
        version,
        ref_version=ref_version,
        mod_ids=mod_ids,
        kinds=kinds,
        cancel=cancel,
        ref_pack=ref_pack,
        target_pack=target_pack,
    )[0]


def scan_differences(
    db: TranslationDB,
    version: str,
    *,
    ref_version: str = REFERENCE_LATEST,
    mod_ids: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
    cancel: Callable[[], bool] | None = None,
    ref_pack: str = "",
    target_pack: str = "",
    progress: Callable[[int, int], None] | None = None,
) -> tuple[list[CrossVersionRow], ExclusionSummary]:
    """一次比對同時得到差異列（:func:`list_differences`）與未列出原因（:func:`explain_exclusions`）。

    目標條目分段與跨版本 JOIN 只做一次：每段讀出內容相同的全部參考（含尚未審核、語系不相容者），
    差異只取「已審核且語系相容」的參考，未列出原因由同一批資料分類。``progress(已處理, 總數)``
    在每段之後呼叫（在背景執行緒；呼叫端自行節流並排回 UI 執行緒）。
    """
    if not db.has_review_state:
        return [], ExclusionSummary()
    target_ids = _target_ids(
        db, version, mod_ids=mod_ids, kinds=kinds, target_pack=target_pack
    )
    total = len(target_ids)
    done = 0
    tick_lock = threading.Lock()

    def tick(count: int) -> None:
        nonlocal done
        with tick_lock:
            done += count
            if progress is not None:
                progress(done, total)

    def scan_part(conn: sqlite3.Connection, lock, ids: list[int]):
        rows: list[CrossVersionRow] = []
        summary = ExclusionSummary()
        for start in range(0, len(ids), _ID_CHUNK):
            if cancel is not None and cancel():
                raise QueryCancelled
            part = ids[start : start + _ID_CHUNK]
            with lock:
                raw = _fetch_candidates(
                    conn,
                    version,
                    ref_version=ref_version,
                    entry_ids=part,
                    ref_pack=ref_pack,
                    target_pack=target_pack,
                )
                raw, locales = _prune_and_resolve(conn, raw)
                built = mark_jar_english(
                    conn,
                    version,
                    _build_rows(
                        (r for r in raw if r[19] in _REVIEWED_STATES and r[20]),
                        ref_pack=ref_pack,
                        target_pack=target_pack,
                    ),
                    part,
                    ref_version=ref_version,
                    ref_pack=ref_pack,
                    target_pack=target_pack,
                )
                by_jar = {row.entry_id for row in built if row.jar_english_same}
                # 原文只差大小寫或空白視為相同；原文真的不同的參考由「原文不同」頁籤列出
                same = [
                    r
                    for r in raw
                    if _same_source(r[4], r[18])
                    and _matches_packs(r, ref_pack, target_pack)
                    and r[0] not in by_jar  # 已依 jar 英文列出，不算「未列出」
                ]
                _classify_exclusions(same, summary, conn, locales)
            rows.extend(row for row in built if row.differs)
            tick(len(part))
        return rows, summary

    if progress is not None:
        progress(0, total)
    results = [scan_part(db._conn, db._lock, target_ids)]
    if cancel is not None and cancel():
        raise QueryCancelled  # 最後一段之後也確認一次，畫面已換條件就不回傳舊結果
    out: list[CrossVersionRow] = []
    merged = ExclusionSummary()
    for rows, part_summary in results:
        out.extend(rows)
        merged.locale_incompatible += part_summary.locale_incompatible
        merged.target_locale_unknown += part_summary.target_locale_unknown
        merged.ref_unreviewed += part_summary.ref_unreviewed
        merged.samples.extend(part_summary.samples)
    del merged.samples[_SAMPLE_LIMIT:]
    return out, merged


def mark_jar_english(
    conn: sqlite3.Connection,
    version: str,
    rows: list[CrossVersionRow],
    target_ids: Sequence[int],
    *,
    ref_version: str = REFERENCE_LATEST,
    ref_pack: str = "",
    target_pack: str = "",
) -> list[CrossVersionRow]:
    """KubeJS 語系條目：沒有原文相同的參考時，改用 jar 英文判斷是不是同一句。

    ``target_ids`` 是這一段的目標條目；已有原文相同參考的條目維持原樣。其餘 KubeJS 語系條目
    重新取出其他版本全部已審核的參考，**不要求來源語系相容、也不要求原文相似**（整合包可能把
    原文從 ``ru_ru`` 換成 ``pt_br``），只留目標與參考所在遊戲版本 jar 英文相同的參考，
    標為 ``jar_english_same``；一個都不符時沿用原本的列（原文不同、待人工判斷）。
    ``ref_version``、``ref_pack``、``target_pack`` 與差異查詢的意義相同。
    """
    same = {row.entry_id for row in rows if not row.source_changed}
    todo = _kubejs_lang_ids(conn, [i for i in target_ids if i not in same])
    if not todo:
        return rows
    raw = [
        r
        for r in _fetch_candidates(
            conn,
            version,
            ref_version=ref_version,
            entry_ids=todo,
            ref_pack=ref_pack,
            target_pack=target_pack,
        )
        if r[19] in _REVIEWED_STATES and _matches_packs(r, ref_pack, target_pack)
    ]
    english = jar_english(conn, {(content_mod_value(r[1], r[2]), r[3]) for r in raw})
    matched = [
        r
        for r in raw
        if same_jar_english(
            english.get((content_mod_value(r[1], r[2]), r[3]), {}), version, r[10]
        )
    ]
    if not matched:
        return rows
    last = _last_review_events(conn, {r[9] for r in matched})
    heads: dict[int, Sequence] = {}
    refs: dict[int, list[VersionRef]] = {}
    for r in matched:
        hid, at = last.get(r[9], (0, None))
        heads.setdefault(r[0], r)
        refs.setdefault(r[0], []).append(
            _ref_from_raw(
                (*r[:14], at if at is not None else r[14], r[15], hid, *r[17:19])
            )
        )
    marked = {
        eid: CrossVersionRow(
            eid,
            head[1],
            head[2],
            head[3],
            head[4],
            head[5] or "",
            None if head[6] is None else int(head[6]),
            head[7] in _REVIEWED_STATES,
            tuple(sorted(refs[eid], key=_ref_order)),
            None if head[8] is None else int(head[8]),
            source_changed=not all(
                _same_source(ref.en_us, head[4]) for ref in refs[eid]
            ),
            jar_english_same=True,
        )
        for eid, head in heads.items()
    }
    kept = [marked.pop(row.entry_id, row) for row in rows]
    return sorted([*kept, *marked.values()], key=lambda row: row.entry_id)


def _kubejs_lang_ids(conn: sqlite3.Connection, entry_ids: Sequence[int]) -> list[int]:
    """``entry_ids`` 之中的 KubeJS 語系條目（只有它們需要比對 jar 英文）。

    以條目編號查詢、在 Python 比對類型：條件寫成 ``kind = ?`` 時規劃器會改走類型索引，
    掃過所有 KubeJS 語系條目。
    """
    if not entry_ids:
        return []
    return [
        int(eid)
        for eid, kind in conn.execute(
            f"SELECT id, kind FROM entry WHERE id IN ({','.join('?' * len(entry_ids))})",
            tuple(entry_ids),
        )
        if kind == KIND_KUBEJS_LANG
    ]


def _same_source(a: str, b: str) -> bool:
    """原文相同或只差大小寫、空白（逐字相同時不必正規化）。"""
    return a == b or loose_text(a) == loose_text(b)


def _fetch_candidates(
    conn: sqlite3.Connection,
    version: str,
    *,
    ref_version: str,
    entry_ids: Sequence[int],
    ref_pack: str,
    target_pack: str,
) -> list[tuple]:
    """目標條目與其他版本內容相同、有譯文的全部參考（不論審核狀態與來源語系）。

    欄位與 :func:`_fetch_rows` 的前 19 欄相同（審核時間先只填譯文列更新時間、歷史編號為 0），
    之後是參考的審核狀態與「來源語系相容」旗標（先填 0）。後兩者與審核歷史由
    :func:`_prune_and_resolve` 只對需要的列批次補上，不在 JOIN 內逐列做相關子查詢。
    """
    scope, params = _scope_sql(entry_ids, None, None)
    pack_scope, pack_params = _pack_sql(ref_pack, target_pack)
    ref_clause = " AND e2.mc_version = ?" if ref_version else ""
    sql = (
        "SELECT e.id, e.kind, e.mod_id, e.key, e.en_us, "
        f"ft.zh_tw, ft.source, {effective_review_sql('ft', True)}, tt.revision, "
        "e2.id, e2.mc_version, fr.zh_tw, fr.source, fr.checker, "
        "COALESCE(tr.updated_at, ''), COALESCE(tr.revision, 0), "
        "0, e2.mod_id, e2.en_us, "
        f"{effective_review_sql('fr', True)}, 0 "
        "FROM entry e "
        "LEFT JOIN effective ft ON ft.entry_id = e.id "
        "LEFT JOIN translation tt ON tt.entry_id = e.id AND tt.source = ft.source "
        f"JOIN {content_table_sql(conn, 'e2')} ON e2.kind = e.kind "
        f"AND {content_mod_sql('e2')} = {content_mod_sql('e')} "
        f"AND {content_key_sql('e2')} = {content_key_sql('e')} "
        f"AND {other_version_sql('e', 'e2')}{ref_clause} "
        "JOIN effective fr ON fr.entry_id = e2.id AND fr.zh_tw <> '' "
        "LEFT JOIN translation tr ON tr.entry_id = e2.id AND tr.source = fr.source "
        f"WHERE e.mc_version = ? AND e.en_us <> ''{scope}{pack_scope}"
    )
    args: list[object] = [
        *([ref_version] if ref_version else []),
        version,
        *params,
        *pack_params,
    ]
    return conn.execute(sql, args).fetchall()


_IN_BATCH = 500


def _origin_locales(
    conn: sqlite3.Connection, entry_ids: Iterable[int]
) -> dict[int, str | None]:
    """批次取得條目的來源語系摘要（與 ``source_locale_sql`` 同一個定義）。

    回傳 ``{條目編號: 語系}``：沒有來源紀錄的條目不在結果內；語系不明（有 NULL 語系或混有多個
    語系）的為 ``None``。
    """
    ids = sorted(set(entry_ids))
    out: dict[int, str | None] = {}
    for start in range(0, len(ids), _IN_BATCH):
        part = ids[start : start + _IN_BATCH]
        for eid, nulls, distinct, locale in conn.execute(
            "SELECT entry_id, SUM(source_locale IS NULL), "
            "COUNT(DISTINCT source_locale), MAX(source_locale) FROM entry_origin "
            f"WHERE entry_id IN ({','.join('?' * len(part))}) GROUP BY entry_id",
            part,
        ):
            out[int(eid)] = locale if not nulls and distinct == 1 else None
    return out


def _locales_match(target_id: int, ref_id: int, locales: dict[int, str | None]) -> bool:
    """``source_locale_match_sql`` 的 Python 版：兩邊都沒有來源紀錄，或語系已知且相同。"""
    if target_id not in locales and ref_id not in locales:
        return True
    target = locales.get(target_id)
    return (
        target is not None
        and not target.startswith("unknown:")
        and locales.get(ref_id) == target
    )


def _last_review_events(
    conn: sqlite3.Connection, entry_ids: Iterable[int]
) -> dict[int, tuple[int, str | None]]:
    """每個條目最後一次審核事件的（歷史編號, 時間）。"""
    ids = sorted(set(entry_ids))
    out: dict[int, tuple[int, str | None]] = {}
    for start in range(0, len(ids), _IN_BATCH):
        part = ids[start : start + _IN_BATCH]
        latest = {
            int(eid): int(hid)
            for eid, hid in conn.execute(
                "SELECT entry_id, MAX(id) FROM history "
                f"WHERE action = '{_REVIEW_ACTION}' "
                f"AND entry_id IN ({','.join('?' * len(part))}) GROUP BY entry_id",
                part,
            )
        }
        if not latest:
            continue
        hids = list(latest.values())
        when = {
            int(hid): at
            for hid, at in conn.execute(
                f"SELECT id, at FROM history WHERE id IN ({','.join('?' * len(hids))})",
                hids,
            )
        }
        out.update({eid: (hid, when.get(hid)) for eid, hid in latest.items()})
    return out


def _prune_and_resolve(
    conn: sqlite3.Connection, raw: list[tuple]
) -> tuple[list[tuple], dict[int, str | None]]:
    """丟掉不可能產生差異的目標，並只對已審核的參考補上語系相容旗標與審核時間。

    參考譯文全都與目標相同的目標，既不會列為差異、也不會被計入未列出原因，先排除就不必做
    任何語系與歷史查詢。審核時間（最後一次審核事件）只對已審核且語系相容的參考批次查詢；
    沒有審核歷史時沿用譯文列的更新時間。
    """
    differing = {r[0] for r in raw if r[11] != (r[5] or "")}
    kept = [r for r in raw if r[0] in differing]
    reviewed = [r for r in kept if r[19] in _REVIEWED_STATES]
    if not reviewed:
        return kept, {}
    locales = _origin_locales(conn, [i for r in reviewed for i in (r[0], r[9])])
    matched = {(r[0], r[9]) for r in reviewed if _locales_match(r[0], r[9], locales)}
    last = _last_review_events(conn, {ref_id for _, ref_id in matched})
    out: list[tuple] = []
    for r in kept:
        if (r[0], r[9]) not in matched:
            out.append(r)
            continue
        hid, at = last.get(r[9], (0, None))
        out.append((*r[:14], at if at is not None else r[14], r[15], hid, *r[17:20], 1))
    return out, locales


@dataclass
class ExclusionSummary:
    """內容相同、但沒有被列為差異的條目：讓使用者知道「為什麼沒列出來」。"""

    locale_incompatible: int = 0  # 有已審核的參考，但來源語系與目標不相容
    target_locale_unknown: int = (
        0  # 其中目標的來源語系未記錄（舊版匯入），重新掃描可補上
    )
    ref_unreviewed: int = 0  # 其他版本只有尚未審核的譯文（依設計不當參考）
    samples: list[str] = field(
        default_factory=list
    )  # 例：「key（目標語系 pt_br、參考語系 unknown:12）」

    @property
    def total(self) -> int:
        return self.locale_incompatible + self.ref_unreviewed


_SAMPLE_LIMIT = 3


def explain_exclusions(
    db: TranslationDB,
    version: str,
    *,
    ref_version: str = REFERENCE_LATEST,
    mod_ids: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
    cancel: Callable[[], bool] | None = None,
    ref_pack: str = "",
    target_pack: str = "",
) -> ExclusionSummary:
    """統計目標版本中「內容相同的其他版本有譯文，卻沒被列為差異」的條目與原因。

    只診斷不寫入。已經有可列出的參考（已審核且語系相容）的條目不計；其餘依原因分類：
    參考已審核但來源語系不相容，或參考尚未審核。
    """
    return scan_differences(
        db,
        version,
        ref_version=ref_version,
        mod_ids=mod_ids,
        kinds=kinds,
        cancel=cancel,
        ref_pack=ref_pack,
        target_pack=target_pack,
    )[1]


def _classify_exclusions(
    rows: Sequence[tuple],
    summary: ExclusionSummary,
    conn: sqlite3.Connection,
    locales: dict[int, str | None],
) -> None:
    """依每個目標的全部參考決定有沒有被擋住的差異；每個目標只計一個原因。

    ``rows`` 是 :func:`_fetch_candidates` 的列。先逐一評估目標的每個參考（是否已審核、語系是否
    相容、譯文是否與目標不同），再決定：

    - 有「已審核、語系相容、譯文不同」的參考：差異會被列出，不計。
    - 否則，有「已審核、譯文不同，但語系不相容」的參考：計為語系不相容（優先）。
    - 否則，有「尚未審核、譯文不同」的參考：計為參考尚未審核。

    相容但譯文相同的參考不構成差異，也不會掩蓋其他參考被擋住的差異。
    ``locales`` 是批次查好的來源語系（:func:`_origin_locales`），計數不再逐筆查詢；
    只有最多 ``_SAMPLE_LIMIT`` 個例子才單筆取語系字串。
    """
    by_target: dict[int, list[tuple]] = {}
    for row in rows:
        by_target.setdefault(int(row[0]), []).append(row)
    for refs in by_target.values():
        target_text = refs[0][5] or ""
        differing = [r for r in refs if r[11] != target_text]
        reviewed = [r for r in differing if r[19] in _REVIEWED_STATES]
        if any(r[20] for r in reviewed):
            continue  # 已經有可列出的差異
        if reviewed:
            summary.locale_incompatible += 1
            target_known = locales.get(refs[0][0])
            if target_known is None or target_known.startswith("unknown:"):
                summary.target_locale_unknown += 1
            if len(summary.samples) < _SAMPLE_LIMIT:
                target_loc = _source_locale(conn, refs[0][0], "e")
                ref_loc = _source_locale(conn, reviewed[0][9], "e2")
                summary.samples.append(
                    f"{refs[0][3]}（目標語系 {target_loc}、參考語系 {ref_loc}）"
                )
        elif differing:
            summary.ref_unreviewed += 1


def _source_locale(conn: sqlite3.Connection, entry_id: int, alias: str) -> str:
    row = conn.execute(
        f"SELECT {source_locale_sql(alias)} FROM entry {alias} WHERE {alias}.id = ?",
        (entry_id,),
    ).fetchone()
    return str(row[0])


def _write_reference(
    db: TranslationDB,
    conn: sqlite3.Connection,
    row: CrossVersionRow,
    ref: VersionRef,
    batch: str,
    actor: str,
) -> int:
    """把參考譯文以已審核狀態寫入目標條目，回傳歷史編號。

    歷史備註記錄參考版本；依 jar 英文判定相同而沿用的另有前綴，可從歷史分辨。

    目標尚未審核：寫入獨立的 ``SRC_CROSS_VERSION`` 列。已審核列一定贏過未審核列，
    目標原本的譯文與來源（例如模組自帶繁中）保留在自己的列，不會被覆寫。
    目標已經是已審核：改寫目標目前生效的那一列。否則新列與目標列同為已審核，誰生效
    取決於來源優先序，參考來源排序較低時套用後畫面不會變。
    """
    overwrite = row.target_reviewed and row.target_source is not None
    target_source = row.target_source if overwrite else SRC_CROSS_VERSION
    if target_source == SRC_MANUAL:
        checker = ref.checker or "人工"
    elif target_source == SRC_CROSS_VERSION:
        checker = ref.checker
    else:
        # 其他來源不記審核者，但「同文統一」的標記要跟著譯文走，不能變成逐筆審核
        checker = SAME_TEXT_CHECKER if ref.checker == SAME_TEXT_CHECKER else ""
    prev = conn.execute(
        "SELECT zh_tw, checker, review_status, revision FROM translation "
        "WHERE entry_id=? AND source=?",
        (row.entry_id, target_source),
    ).fetchone()
    conn.execute(
        "INSERT INTO translation (entry_id, source, zh_tw, checker, review_status) "
        "VALUES (?,?,?,?, 'reviewed') "
        "ON CONFLICT(entry_id, source) DO UPDATE SET "
        "zh_tw=excluded.zh_tw, checker=excluded.checker, "
        "review_status='reviewed', updated_at=CURRENT_TIMESTAMP",
        (row.entry_id, target_source, ref.zh_tw, checker),
    )
    written = conn.execute(
        "SELECT checker, revision FROM translation WHERE entry_id=? AND source=?",
        (row.entry_id, target_source),
    ).fetchone()
    cur = conn.execute(
        "INSERT INTO history (entry_id, batch, actor, action, old_zh_tw, new_zh_tw, "
        "prev_manual, note, prev_checker, prev_review_status, new_checker, "
        "new_review_status, prev_revision, new_revision, source_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            row.entry_id,
            batch,
            actor,
            _REVIEW_ACTION,
            row.target_zh_tw,
            ref.zh_tw,
            prev[0] if prev else None,
            f"{_JAR_NOTE_PREFIX if row.jar_english_same else _NOTE_PREFIX}{ref.version}",
            prev[1] if prev else None,
            (prev[2] if prev[2] is not None else "") if prev else None,
            written[0],
            "reviewed",
            prev[3] if prev else None,
            written[1],
            target_source,
        ),
    )
    return int(cur.lastrowid or 0)


def reuse_reviewed(
    db: TranslationDB,
    version: str,
    *,
    entry_ids: Iterable[int],
    actor: str = "",
) -> ReuseResult:
    """匯入後自動沿用其他版本已審核的相同譯文。

    只處理 ``entry_ids``：本次匯入交易實際新增的條目或新增譯文的條目，不靠時間推測，
    所以同一秒內先前的資料不會被誤納入。參考譯文一致且目標尚未審核才寫入；
    衝突與「目標已審核且不同」只計數。同樣的匯入重跑不會再寫入（目標已等於參考）。
    原文不同的 KubeJS 語系條目，jar 英文相同時視為同一句（:func:`mark_jar_english`）。
    """
    result = ReuseResult()
    ids = sorted({int(i) for i in entry_ids})
    if not db.has_review_state or not ids:
        return result
    batch = uuid.uuid4().hex
    with db._tx(bump_generation_on_noop=False, keep_review=True) as conn:
        for start in range(0, len(ids), _ID_CHUNK):
            part = ids[start : start + _ID_CHUNK]
            rows = mark_jar_english(
                conn,
                version,
                _fetch_rows(
                    conn, version, ref_version=REFERENCE_LATEST, entry_ids=part
                ),
                part,
            )
            for row in rows:
                _reuse_one(db, conn, row, batch, actor, result)
        db._refresh(conn, result.entry_ids)
    return result


def reference_issues(row: CrossVersionRow, ref: VersionRef) -> list[str]:
    """參考譯文與「目標」原文的格式差異（色碼、佔位符、換行、指南標記）；沒有差異回傳空串列。

    沿用一律以目標的原文對照：原文不同但 jar 英文相同的條目，目標原文才是寫入後實際比對的基準。
    """
    if not row.en_us:
        return []
    return translation_issues(row.en_us, ref.zh_tw, kind=row.kind)


def target_issues(row: CrossVersionRow) -> list[str]:
    """目標目前譯文與自己原文的格式差異；沒有原文或沒有譯文時回傳空串列。"""
    if not row.en_us or not row.target_zh_tw:
        return []
    return translation_issues(row.en_us, row.target_zh_tw, kind=row.kind)


def _reuse_one(
    db: TranslationDB,
    conn: sqlite3.Connection,
    row: CrossVersionRow,
    batch: str,
    actor: str,
    result: ReuseResult,
) -> None:
    if not row.differs:
        return
    if row.source_changed and not row.jar_english_same:
        result.source_changed += 1  # 原文不同：不自動沿用，留給差異審核逐筆判斷
    elif row.conflict:
        result.conflicts += 1
    elif row.target_reviewed:
        result.skipped_reviewed += 1
    elif reference_issues(row, row.reference):
        result.quality_blocked += 1  # 不自動沿用格式有問題的譯文；留給差異審核逐筆確認
    else:
        hid = _write_reference(db, conn, row, row.reference, batch, actor)
        result.applied += 1
        result.jar_english += int(row.jar_english_same)
        result.entry_ids.append(row.entry_id)
        result.history_id = result.history_id or hid


def apply_references(
    db: TranslationDB, items: Iterable[ApplyItem], *, actor: str = ""
) -> ReuseResult:
    """套用使用者選定的參考譯文（同一批可整批還原）。

    每一筆都在寫入的交易內重新讀取目前狀態；目標或參考與畫面所見不同（譯文、來源、
    審核狀態、revision 任一項）就略過並計入 ``stale``，不覆蓋較新的修改。
    """
    result = ReuseResult()
    if not db.has_review_state:
        return result
    batch = uuid.uuid4().hex
    with db._tx(bump_generation_on_noop=False, keep_review=True) as conn:
        for item in items:
            current = _current_row(conn, item)
            if current is None:
                result.stale += 1
                continue
            row, ref = current
            if not item.confirmed_quality and reference_issues(row, ref):
                result.quality_blocked += 1
                continue
            hid = _write_reference(db, conn, row, ref, batch, actor)
            result.applied += 1
            result.entry_ids.append(row.entry_id)
            result.history_id = result.history_id or hid
        db._refresh(conn, result.entry_ids)
    return result


def _current_row(
    conn: sqlite3.Connection, item: ApplyItem
) -> tuple[CrossVersionRow, VersionRef] | None:
    """依畫面期待值重新讀取一筆；目標或參考有任何關鍵狀態不同就回傳 None。

    只讀選定參考所在的整合包資料夾（KubeJS／FTB）：畫面可能把參考固定在某個整合包版本，
    同遊戲版本的其他整合包若有原文與目標相同的參考，會讓這一列的分類（原文相同／不同）
    與參考清單和畫面不同，選定的參考就找不到而被誤判為過期。
    """
    head = conn.execute(
        "SELECT mc_version FROM entry WHERE id=?", (item.entry_id,)
    ).fetchone()
    ref_head = conn.execute(
        "SELECT kind, mod_id FROM entry WHERE id=?", (item.ref_entry_id,)
    ).fetchone()
    if head is None or ref_head is None:
        return None
    ref_pack = pack_label(ref_head[0], ref_head[1])
    # 與差異審核同一套規則（含 jar 英文相同的參考），否則畫面上的列在這裡會被當成過期
    rows = mark_jar_english(
        conn,
        head[0],
        _fetch_rows(
            conn,
            head[0],
            ref_version=item.ref_version,
            entry_ids=[item.entry_id],
            ref_pack=ref_pack,
        ),
        [item.entry_id],
        ref_version=item.ref_version,
        ref_pack=ref_pack,
    )
    row = next((r for r in rows if r.entry_id == item.entry_id), None)
    if row is None:
        return None
    if (
        row.target_zh_tw != item.expected_target_zh_tw
        or row.target_source != item.expected_target_source
        or row.target_reviewed != item.expected_target_reviewed
        or row.target_revision != item.expected_target_revision
    ):
        return None
    ref = next(
        (
            r
            for r in row.refs
            if r.entry_id == item.ref_entry_id
            and r.version == item.ref_version
            and r.zh_tw == item.expected_ref_zh_tw
            and r.revision == item.expected_ref_revision
        ),
        None,
    )
    return None if ref is None else (row, ref)


_SCAN_CACHE_SIZE = 4
_SCAN_CACHE_LOCK = threading.Lock()


def _copy_scan(
    result: tuple[list[CrossVersionRow], ExclusionSummary],
) -> tuple[list[CrossVersionRow], ExclusionSummary]:
    """回傳快取內容的副本（列是不可變的；清單與統計物件各自複製，呼叫端改了不影響快取）。"""
    rows, summary = result
    return list(rows), replace(summary, samples=list(summary.samples))


class CrossVersionReviewMixin:
    """``TranslationDB`` 的跨版本沿用／差異審核方法。"""

    def reuse_reviewed_translations(
        self, version: str, *, entry_ids: Iterable[int], actor: str = ""
    ) -> ReuseResult:
        return reuse_reviewed(self, version, entry_ids=entry_ids, actor=actor)  # type: ignore[arg-type]

    def list_cross_version_differences(
        self,
        version: str,
        *,
        ref_version: str = REFERENCE_LATEST,
        mod_ids: Sequence[str] | None = None,
        kinds: Sequence[str] | None = None,
        cancel: Callable[[], bool] | None = None,
        ref_pack: str = "",
        target_pack: str = "",
    ) -> list[CrossVersionRow]:
        return list_differences(
            self,  # type: ignore[arg-type]
            version,
            ref_version=ref_version,
            mod_ids=mod_ids,
            kinds=kinds,
            cancel=cancel,
            ref_pack=ref_pack,
            target_pack=target_pack,
        )

    def scan_cross_version_differences(
        self,
        version: str,
        *,
        ref_version: str = REFERENCE_LATEST,
        mod_ids: Sequence[str] | None = None,
        kinds: Sequence[str] | None = None,
        cancel: Callable[[], bool] | None = None,
        ref_pack: str = "",
        target_pack: str = "",
        progress: Callable[[int, int], None] | None = None,
    ) -> tuple[list[CrossVersionRow], ExclusionSummary]:
        """:func:`scan_differences` 加上程序內結果快取。

        快取鍵含資料世代（``_cache_generation``：``data_gen`` 加外部寫入序號）與全部查詢條件，
        資料沒變時重開對話框、換頁籤再換回來都直接回傳；任何寫入（套用、審核、匯入）都讓
        世代改變而重新比對。只保留最近 ``_SCAN_CACHE_SIZE`` 組；被取消或比對期間世代又變了
        的結果不存。
        """
        gen = self._cache_generation()  # type: ignore[attr-defined]
        key = (
            gen,
            version,
            ref_version,
            ref_pack,
            target_pack,
            tuple(mod_ids or ()),
            tuple(kinds or ()),
        )
        cache = self.__dict__.setdefault("_cross_version_scan_cache", {})
        with _SCAN_CACHE_LOCK:
            hit = cache.get(key)
            if hit is not None:
                cache[key] = cache.pop(key)  # 最近使用的排到最後
        if hit is not None:
            return _copy_scan(hit)
        result = scan_differences(
            self,  # type: ignore[arg-type]
            version,
            ref_version=ref_version,
            mod_ids=mod_ids,
            kinds=kinds,
            cancel=cancel,
            ref_pack=ref_pack,
            target_pack=target_pack,
            progress=progress,
        )
        if self._cache_generation() == gen:  # type: ignore[attr-defined]
            with _SCAN_CACHE_LOCK:
                cache[key] = result
                while len(cache) > _SCAN_CACHE_SIZE:
                    cache.pop(next(iter(cache)))
        return _copy_scan(result)

    def explain_cross_version_exclusions(
        self,
        version: str,
        *,
        ref_version: str = REFERENCE_LATEST,
        mod_ids: Sequence[str] | None = None,
        kinds: Sequence[str] | None = None,
        cancel: Callable[[], bool] | None = None,
        ref_pack: str = "",
        target_pack: str = "",
    ) -> ExclusionSummary:
        return explain_exclusions(
            self,  # type: ignore[arg-type]
            version,
            ref_version=ref_version,
            mod_ids=mod_ids,
            kinds=kinds,
            cancel=cancel,
            ref_pack=ref_pack,
            target_pack=target_pack,
        )

    def pack_versions(self, version: str) -> list[str]:
        """某個遊戲版本中出現過的整合包資料夾名稱（KubeJS／FTB；由模組清單推得，有快取）。"""
        return sorted(
            {
                label
                for mod_id in self.mods(version)  # type: ignore[attr-defined]
                if (label := pack_label(KIND_KUBEJS_LANG, mod_id))
            }
        )

    def pack_mods(self, version: str, pack: str) -> list[str]:
        """某個遊戲版本中屬於指定整合包資料夾的 KubeJS／FTB 模組識別。"""
        return [
            mod_id
            for mod_id in self.mods(version)  # type: ignore[attr-defined]
            if pack_label(KIND_KUBEJS_LANG, mod_id) == pack
        ]

    def pack_scopes(self, version: str) -> list[str]:
        """某個遊戲版本中出現過的模組包身分（KubeJS／FTB；由模組清單推得，有快取）。"""
        return sorted(
            {
                scope
                for mod_id in self.mods(version)  # type: ignore[attr-defined]
                if (scope := pack_scope_of(mod_id))
            }
        )

    def pack_scope_mods(self, version: str, scope: str) -> list[str]:
        """某個遊戲版本中屬於指定模組包身分的 KubeJS／FTB 模組識別。"""
        return [
            mod_id
            for mod_id in self.mods(version)  # type: ignore[attr-defined]
            if pack_scope_of(mod_id) == scope
        ]

    def apply_cross_version_references(
        self, items: Iterable[ApplyItem], *, actor: str = ""
    ) -> ReuseResult:
        return apply_references(self, items, actor=actor)  # type: ignore[arg-type]
