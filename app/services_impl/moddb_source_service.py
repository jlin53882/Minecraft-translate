"""Source identity helpers shared by Mod DB services and views."""

from __future__ import annotations

from dataclasses import dataclass

from app.services_impl.moddb_service import SRC_AI, SRC_JAR_CN, SRC_MANUAL
from translation_tool.translation_db import source_priority
from translation_tool.translation_db.schema import (
    BUILTIN_SOURCE_NAMES,
    CUSTOM_SOURCE_BASE,
    SRC_AI_REPAIR,
    SRC_CUSTOM,
)
from translation_tool.translation_db.settings import (
    DbSettings,
    clean_source_names,
    ensure_custom_sources,
    forget_priority_lines,
    load_db_settings,
    normalize_db_path,
    open_db_for_output,
    prune_unused_custom_sources,
    read_custom_sources,
    read_stored_priority,
    serialize_priority_lines,
)
from translation_tool.translation_db.source_catalog import (
    DEFAULT_SOURCE_CATALOG,
    SourceCatalog,
)
from translation_tool.translation_db.source_priority import PriorityPreview

# 審核狀態與生效來源各自獨立：來源標籤只顯示來源，審核狀態另外顯示
REVIEW_STATUS_LABELS = {
    "unreviewed": "未審核",
    "reviewed": "人工已審核",
    "legacy_unknown": "人工已審核",
}
# 卡片上額外顯示的審核標籤；未審核是預設狀態，不顯示
REVIEW_BADGE_LABELS = {
    status: label
    for status, label in REVIEW_STATUS_LABELS.items()
    if status != "unreviewed"
}


def builtin_source_codes() -> tuple[int, ...]:
    """Return built-in source IDs for UI filters without exposing DB schema imports."""
    return tuple(BUILTIN_SOURCE_NAMES)


def normalize_priority_config(config: dict) -> None:
    """Persist registered priorities as database-scoped collision-proof tokens."""
    db_config = config.setdefault("translation_db", {})
    path = DbSettings(path=normalize_db_path(db_config.get("path"))).resolved_path()
    catalog = SourceCatalog.from_registry(read_custom_sources(path))
    db_config["priority"] = serialize_priority_lines(db_config.get("priority"), catalog)


def register_configured_sources(config: dict) -> list[str]:
    """把設定裡新輸入的來源名稱登錄到資料庫；只在使用者儲存設定時呼叫。

    回傳因資料庫停止寫入或被占用而沒有登錄的名稱；資料庫尚未建立時不算，建立時會登錄。
    """
    db_config = config.get("translation_db", {}) or {}
    path = DbSettings(path=normalize_db_path(db_config.get("path"))).resolved_path()
    names = clean_source_names(db_config.get("priority"))
    catalog = SourceCatalog.from_registry(ensure_custom_sources(path, names))
    if not path.is_file():
        return []
    return [
        name
        for name in names
        if catalog.resolve(name) is None
        and not name.startswith(("builtin:", "custom:"))
    ]


@dataclass(frozen=True)
class PriorityState:
    """設定要求的來源優先序和資料庫目前使用的是否相同。"""

    current: tuple[int, ...]
    wanted: tuple[int, ...]
    problem: str = ""  # 資料庫的紀錄遺失或無法解讀
    unknown: tuple[int, ...] = ()  # 資料庫的順序裡沒有登錄名稱的代碼

    @property
    def pending(self) -> bool:
        return bool(self.problem) or self.current != self.wanted


def priority_state() -> PriorityState | None:
    """依已儲存的設定比對來源優先序（只讀）；沒有資料庫，或沒有設定順序也沒有異常時回傳 ``None``。"""
    settings = load_db_settings()
    stored = read_stored_priority(settings.resolved_path())
    unknown = source_priority.unknown_codes(
        stored.codes, settings.source_catalog.custom_codes
    )
    if not stored.exists or not (settings.priority_lines or stored.problem or unknown):
        return None
    wanted = settings.configured_priority if settings.priority_lines else stored.codes
    return PriorityState(stored.codes, wanted, stored.problem, unknown)


def priority_label(codes: tuple[int, ...]) -> str:
    """以來源名稱顯示優先序，優先的在前。"""
    catalog = load_db_settings().source_catalog
    return " > ".join(catalog.label(code) for code in codes)


def preview_configured_priority() -> PriorityPreview:
    """設定的來源優先序套用到資料庫後會換掉哪些內容（只讀）。"""
    settings = load_db_settings()
    db = open_db_for_output(settings, readonly=True)
    if db is None:
        raise ValueError("資料庫尚未建立")
    try:
        return db.preview_priority(settings.configured_priority)
    finally:
        db.close()


def apply_configured_priority(preview: PriorityPreview) -> None:
    """套用剛才預覽的來源優先序；預覽後設定、資料庫檔案或資料改變就停止。"""
    settings = load_db_settings()
    db = open_db_for_output(settings)
    if db is None:
        raise ValueError("資料庫尚未建立")
    try:
        db.set_priority(
            settings.configured_priority,
            reason="在設定頁套用來源優先順序",
            expected_token=preview.token,
        )
    finally:
        db.close()


def priority_display_lines(names, database_path: str | None = None) -> list[str]:
    """Render stored source identity tokens as readable labels for the settings UI."""
    path = DbSettings(path=normalize_db_path(database_path)).resolved_path()
    catalog = SourceCatalog.from_registry(read_custom_sources(path))
    display_lines = []
    seen: set[int] = set()
    for name in clean_source_names(names):
        code = catalog.resolve(name)
        if code is None:
            display_lines.append(name)
            continue
        code = catalog.canonical_code(code)
        if code in seen:
            continue
        seen.add(code)
        label = catalog.label(code)
        # A custom source that reuses a built-in label is folded onto that
        # built-in (canonical_code), so the plain label already means ``code``.
        # Only show the stable token when the label would resolve elsewhere.
        resolved = catalog.resolve(label)
        same = resolved is not None and catalog.canonical_code(resolved) == code
        display_lines.append(label if same else catalog.token_for(code))
    return display_lines


def priority_database_identity(database_path: str | None = None) -> str:
    """Return the normalized resolved path used to scope custom source IDs."""
    return str(DbSettings(path=normalize_db_path(database_path)).resolved_path())


def priority_has_custom_sources(names, database_path: str | None = None) -> bool:
    """Whether a priority list carries database-local custom source identities."""
    path = DbSettings(path=normalize_db_path(database_path)).resolved_path()
    catalog = SourceCatalog.from_registry(read_custom_sources(path))
    return any(
        code is not None and code >= CUSTOM_SOURCE_BASE
        for code in (catalog.resolve(name) for name in clean_source_names(names))
    )


def priority_custom_source_lines(
    names, database_path: str | None = None
) -> tuple[str, ...]:
    """Return entered lines that still resolve to custom IDs in this database."""
    path = DbSettings(path=normalize_db_path(database_path)).resolved_path()
    catalog = SourceCatalog.from_registry(read_custom_sources(path))
    return tuple(
        name
        for name in clean_source_names(names)
        if (code := catalog.resolve(name)) is not None and code >= CUSTOM_SOURCE_BASE
    )


def prune_unused_custom_sources_report(
    database_path: str | None = None,
) -> tuple[list[str], list[str], set[str]]:
    """清除沒有資料引用的自訂來源；回傳 ``(已移除, 仍在使用, 設定中指向已移除來源的寫法)``。"""
    path = DbSettings(path=normalize_db_path(database_path)).resolved_path()
    before = SourceCatalog.from_registry(read_custom_sources(path))
    removed, kept = prune_unused_custom_sources(path)
    gone = {
        token for name in removed for token in (name, f"custom:{before.resolve(name)}")
    }
    if gone:
        forget_priority_lines(gone)
    return removed, kept, gone


def source_catalog_for(db) -> SourceCatalog:
    """Return the database-scoped source catalog, or built-ins without a DB."""
    return db.source_catalog if db is not None else DEFAULT_SOURCE_CATALOG


def source_label(
    source: int | None,
    catalog: SourceCatalog | None = None,
    review_status: str | None = None,
) -> str:
    """來源名稱；帶 ``review_status`` 時在後面接審核標籤（純文字場合用，卡片用兩個標籤）。"""
    catalog = catalog or DEFAULT_SOURCE_CATALOG
    name = catalog.label(source)
    badge = REVIEW_BADGE_LABELS.get(review_status or "")
    if badge is None:
        return name
    if source == SRC_MANUAL and review_status in ("reviewed", "legacy_unknown"):
        return badge  # 「人工」＋「人工已審核」合成一個詞
    return f"{name}・{badge}"


def source_tone(source: int | None) -> str:
    """Give custom source identities a repeatable palette for overview charts."""
    if source == SRC_MANUAL:
        return "ench"
    if source == SRC_JAR_CN:
        return "gold"
    if source in {SRC_AI, SRC_AI_REPAIR} or source is None:
        return "neutral"
    if source >= CUSTOM_SOURCE_BASE:
        palette = ("dia", "red", "em", "gold", "ench", "neutral")
        return palette[(int(source) - CUSTOM_SOURCE_BASE) % len(palette)]
    if source == SRC_CUSTOM:
        return "red"
    return "dia"
