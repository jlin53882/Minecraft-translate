"""Background data snapshots for Mod DB tabs."""

from __future__ import annotations

from dataclasses import replace

from app.services_impl.moddb_service import (
    QueryInterrupt,
    database_data_generation,
    moddb_read_snapshot,
    mods_in_pack,
    pack_scopes_of,
    version_choices,
)
from app.services_impl.moddb_source_service import (
    CUSTOM_SOURCE_BASE,
    source_catalog_for,
)
from app.views.moddb.entries_panel import PAGE_SIZE
from app.views.moddb.entry_filters import database_identity

ALL_MODS = "__all__"


def load_panel_snapshot(
    key: str, request: dict, settings, interrupt: QueryInterrupt | None = None
) -> dict:
    """Read tab data from a worker-owned, read-only connection."""
    snapshot = {
        "key": key,
        "identity": None,
        "error": None,
        "keep_scroll": (
            bool(request.get("keep_scroll")) if key == "entries" else False
        ),
    }
    snapshot["effective_source_codes"] = ()
    with moddb_read_snapshot(settings, interrupt=interrupt) as db:
        snapshot["identity"] = _database_identity(db)
        snapshot["source_catalog"] = source_catalog_for(db)
        snapshot["db_generation"] = database_data_generation(db)
        if key == "entries":
            return _load_entries_snapshot(db, request, settings, snapshot)
        if key == "scan":
            snapshot["versions"] = version_choices(db)
            snapshot["database_versions"] = set(db.versions()) if db else set()
            return snapshot
        if key == "translate":
            return _load_translate_snapshot(db, request, snapshot)
        raise ValueError(f"未知 Mod DB 頁籤：{key}")


def _read_entries_page(db, criteria, request: dict) -> dict:
    """讀一頁條目、這頁的智慧校對標記與要顯示的詳情（頁碼超過最後一頁就退回最後一頁）。

    詳情選取規則：沿用 ``selected_id``；它不在這一頁時用 ``fallback_index``（儲存後
    選同一個位置的下一筆），都沒有就選第一筆。
    """
    page = max(1, int(request.get("page", 1)))
    rows, total, error, detail = [], 0, None, None
    marks: dict = {}
    try:
        rows, total = db.list_entries(
            criteria=criteria, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE
        )
        last_page = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > last_page:
            page = last_page
            rows, total = db.list_entries(
                criteria=criteria, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE
            )
    except ValueError as exc:
        error = str(exc)
    row_ids = {row.id for row in rows}
    selected_id = request.get("selected_id")
    fallback_index = request.get("fallback_index")
    if selected_id in row_ids:
        target_id = selected_id
    elif rows and fallback_index is not None:
        target_id = rows[min(max(fallback_index, 0), len(rows) - 1)].id
    else:
        target_id = rows[0].id if rows else None
    if target_id is not None:
        detail = db.entry_detail(target_id)
    if error is None:
        marks = db.smart_review_marks(sorted(row_ids))
    return {
        "rows": rows,
        "total": total,
        "page": page,
        "list_error": error,
        "detail": detail,
        "smart_review_marks": marks,
    }


def _load_entries_snapshot(db, request: dict, settings, snapshot: dict) -> dict:
    scope = _resolve_entries_scope(db, request, settings)
    page_data = {
        "rows": [],
        "total": 0,
        "page": max(1, int(request.get("page", 1))),
        "list_error": None,
        "detail": None,
        "smart_review_marks": {},
    }
    if db is not None and scope["version"]:
        page_data = _read_entries_page(db, scope["criteria"], request)
    snapshot.update(
        page_data,
        versions=scope["versions"],
        version=scope["version"],
        mods=scope["mods"],
        packs=scope["packs"],
        pack=scope["pack"],
        pack_mod_ids=scope["pack_mod_ids"],
        kinds=scope["kinds"],
        effective_source_codes=scope["source_codes"],
        source=scope["source"],
        filter_options_are_filtered=scope["options_are_filtered"],
        mod_id=scope["mod_id"],
        kind=scope["kind"],
    )
    return snapshot


def load_entries_filter_snapshot(
    settings, request: dict, interrupt: QueryInterrupt | None = None
) -> dict:
    """Query a filtered page on a worker-owned read-only SQLite snapshot.

    ``interrupt`` 讓較新的請求取代這次查詢（拋出 ``QueryCancelled``）。
    """
    with moddb_read_snapshot(settings, interrupt=interrupt) as db:
        return _entries_filter_snapshot(db, settings, request)


def _entries_filter_snapshot(db, settings, request: dict) -> dict:
    # 只換頁、或只有篩選條件變了（選項稍後由 ``load_entries_options_snapshot`` 補上）：
    # 版本／模組／類型沒換，清單直接用請求裡的條件查詢，不重算選項。
    page_only = bool(request.get("page_only")) or bool(request.get("defer_options"))
    snapshot = {
        "key": "entries",
        "identity": _database_identity(db),
        "source_catalog": source_catalog_for(db),
        "db_generation": None,
        "filter_only": True,
        "filter_options_ready": not page_only,
        "options_deferred": bool(request.get("defer_options"))
        and not request.get("page_only"),
        "keep_scroll": bool(request.get("keep_scroll")),
        "versions": [],
        "version": request.get("version"),
        "mods": [],
        "packs": [],
        "pack": request.get("pack"),
        "pack_mod_ids": request["criteria"].pack_mod_ids,
        "kinds": [],
        "effective_source_codes": (),
        "source": None,
        "filter_options_are_filtered": False,
        "mod_id": request.get("mod_id"),
        "kind": request.get("kind"),
        "page": max(1, int(request.get("page", 1))),
        "rows": [],
        "smart_review_marks": {},
        "total": 0,
        "list_error": None,
        "detail": None,
    }
    if db is None:
        return snapshot
    snapshot["db_generation"] = database_data_generation(db)
    if page_only:
        # 只換頁：篩選條件與下拉選項都沒變，不必重算版本／模組／來源選項。
        snapshot.update(_read_entries_page(db, request["criteria"], request))
        return snapshot
    scope = _resolve_entries_scope(db, request, settings)
    snapshot.update(
        _read_entries_page(db, scope["criteria"], request),
        versions=scope["versions"],
        version=scope["version"],
        mods=scope["mods"],
        packs=scope["packs"],
        pack=scope["pack"],
        pack_mod_ids=scope["pack_mod_ids"],
        kinds=scope["kinds"],
        effective_source_codes=scope["source_codes"],
        source=scope["source"],
        filter_options_are_filtered=scope["options_are_filtered"],
        mod_id=scope["mod_id"],
        kind=scope["kind"],
    )
    return snapshot


def load_entries_options_snapshot(
    settings, request: dict, interrupt: QueryInterrupt | None = None
) -> dict:
    """第二階段：目前篩選條件下的模組／來源選項（在 worker 的唯讀連線讀取）。

    清單已先顯示；這裡才做搜尋等條件需要的整個版本掃描。``scope_changed`` 表示版本、模組、
    類型或來源在解析後和請求不同（例如來源選項已不存在），呼叫端要改走完整重載。
    """
    snapshot = {"key": "entries", "options_only": True, "error": None}
    with moddb_read_snapshot(settings, interrupt=interrupt) as db:
        if db is None:
            return snapshot
        snapshot["identity"] = _database_identity(db)
        snapshot["source_catalog"] = source_catalog_for(db)
        scope = _resolve_entries_scope(db, request, settings)
    requested = request["criteria"]
    resolved = scope["criteria"]
    snapshot.update(
        versions=scope["versions"],
        version=scope["version"],
        mods=scope["mods"],
        packs=scope["packs"],
        pack=scope["pack"],
        pack_mod_ids=scope["pack_mod_ids"],
        kinds=scope["kinds"],
        effective_source_codes=scope["source_codes"],
        source=scope["source"],
        filter_options_are_filtered=scope["options_are_filtered"],
        mod_id=scope["mod_id"],
        kind=scope["kind"],
        scope_changed=(
            resolved.version,
            resolved.mod_id,
            resolved.kind,
            resolved.source,
            resolved.pack_mod_ids,
        )
        != (
            requested.version,
            requested.mod_id,
            requested.kind,
            requested.source,
            requested.pack_mod_ids,
        ),
    )
    return snapshot


def _resolve_entries_scope(db, request: dict, settings) -> dict:
    """解析條目頁的版本、選值與依進階條件縮減後的下拉選項。"""
    versions = db.versions() if db else []
    requested_criteria = request["criteria"]
    requested_version = request.get("version") or requested_criteria.version
    version = requested_version if requested_version in versions else None
    if version is None and settings.version in versions:
        version = settings.version
    if version is None and versions:
        version = versions[0]

    available_mods = db.mods(version) if db and version else []
    kinds = db.kinds(version) if db and version else []
    packs = db.pack_scopes(version) if db and version else []
    pack = request.get("pack") if request.get("pack") in packs else None
    # 整合包版本解析成它的模組清單：清單、筆數與下拉選項都用同一個條件
    pack_mod_ids = tuple(db.pack_scope_mods(version, pack)) if pack else None
    allowed_mods = available_mods if pack_mod_ids is None else pack_mod_ids
    mod_id = request.get("mod_id") if request.get("mod_id") in allowed_mods else None
    kind = request.get("kind") if request.get("kind") in kinds else None
    source_codes = db.effective_source_codes(version) if db and version else ()
    source = requested_criteria.source
    if (
        source is not None
        and source >= CUSTOM_SOURCE_BASE
        and source not in source_codes
    ):
        source = None

    criteria = replace(
        requested_criteria,
        version=version or requested_criteria.version,
        mod_id=mod_id,
        kind=kind,
        source=source,
        pack_mod_ids=pack_mod_ids,
    )
    # module/source 選單描述的是目前可達的結果 scope，不只是選用的日期／品質進階條件。
    # status、state、搜尋、kind 與固定條目條件都可能從結果中排除某個 module 或 source；
    # 若忽略這些條件，資料庫寫入後下拉選單就可能保留已沒有符合列的 module。
    options_are_filtered = bool(
        criteria.mod_id is not None
        or criteria.pack_mod_ids is not None
        or criteria.kind is not None
        or criteria.source is not None
        or criteria.state != "all"
        or criteria.query.strip()
        or criteria.review_status is not None
        or criteria.smart_review is not None
        or criteria.entry_ids is not None
        or criteria.include_ids is not None
        or bool(criteria.exclude_ids)
        or criteria.time is not None
        or criteria.has_brace_word
        or criteria.quality.active
    )
    if options_are_filtered and db is not None and version:
        filtered_mods, filtered_sources = db.filter_option_values(criteria)
        filtered_kinds = db.kind_option_values(criteria)
        # 選值在進階條件下沒有符合條目時，仍要保留原選值；
        # 清空它會把條件放寬成其他模組／來源／類型，讓使用者看到錯誤範圍的結果。
        mods = sorted(set(filtered_mods) | ({mod_id} if mod_id is not None else set()))
        kinds = sorted(set(filtered_kinds) | ({kind} if kind is not None else set()))
        source_codes = tuple(
            sorted(set(filtered_sources) | ({source} if source is not None else set()))
        )
    else:
        mods = available_mods

    return {
        "versions": versions,
        "version": version,
        "mods": mods,
        "packs": packs,
        "pack": pack,
        "pack_mod_ids": pack_mod_ids,
        "kinds": kinds,
        "source_codes": source_codes,
        "source": source,
        "mod_id": mod_id,
        "kind": kind,
        "criteria": criteria,
        "options_are_filtered": options_are_filtered,
    }


def _load_translate_snapshot(db, request: dict, snapshot: dict) -> dict:
    versions = db.versions() if db else []
    selected_version = request.get("version")
    version = (
        selected_version
        if selected_version in versions
        else (versions[0] if versions else None)
    )
    mods = db.mods(version) if db and version else []
    packs = pack_scopes_of(mods)
    pack = request.get("pack") if request.get("pack") in packs else None
    pack_mods = mods_in_pack(mods, pack)
    selected_mod = request.get("mod")
    mod = selected_mod if selected_mod in pack_mods else ALL_MODS
    # 選了模組包版本、沒選模組：範圍是該模組包的所有模組
    mod_ids = (mod,) if mod != ALL_MODS else (tuple(pack_mods) if pack else ())
    kinds = db.kinds(version) if db and version else []
    kind = request.get("kind") if request.get("kind") in kinds else None
    missing, reusable, merged_groups = _translate_scope_counts(
        db,
        version,
        mod_ids,
        kind,
        reuse=bool(request.get("reuse")),
        variants=bool(request.get("variants")),
    )
    # 背景刷新只更新快速計數；完整批次規劃由預覽／開始翻譯時的 service
    # 使用同一份 items、session 與 planner 計算，避免每次範圍變更都掃完整版本。
    snapshot.update(
        versions=versions,
        version=version,
        mods=mods,
        pack=pack,
        mod=mod,
        kinds=kinds,
        kind=kind,
        missing=missing,
        reusable=reusable,
        merged_groups=merged_groups,
        planned_items=None,
        planned_batches=None,
        # 沒勾「包含其他原文」時，另外告訴使用者有多少份沒算進來
        excluded_variants=0
        if request.get("variants") or not db or not version
        else db.count_untranslated_variants(version, mod_ids, kind=kind),
    )
    return snapshot


def _translate_scope_counts(
    db, version, mod_ids, kind, *, reuse: bool, variants: bool
) -> tuple[int, int, int]:
    """批次機翻範圍的快速計數：（未翻譯, 可沿用, 相同原文合併後的組數估算）。

    ``variants``＝勾選「包含其他原文」：沒有譯文的其他原文也算進未翻譯與組數估算
    （它們沒有可沿用的跨版本譯文，也不併入條目的組數估算，所以以上限估計）。
    """
    if not db or not version:
        return 0, 0, 0
    missing = db.count_untranslated(version, mod_ids, kind=kind)
    reusable = db.count_reusable(version, mod_ids, kind=kind) if reuse else 0
    # 相同原文合併後的組數（SQL 估算，不建立 items）；精確送 AI 筆數由預覽計算
    merged_groups = db.count_untranslated_merged(version, mod_ids, kind=kind)
    if variants:
        extra = db.count_untranslated_variants(version, mod_ids, kind=kind)
        missing, merged_groups = missing + extra, merged_groups + extra
    return missing, reusable, merged_groups


def _database_identity(db):
    return database_identity(db)
