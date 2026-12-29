"""settings.py

讀取 ``translation_db`` 設定並開啟資料庫。介面操作用 :func:`open_db`，資料庫缺檔或無法開啟時
回傳 None；頁面的一次性查詢用 :func:`query_db`，只讀取，讀不到時丟出原因；
會產生成品的流程用 :func:`open_db_for_output`，資料庫不能用時丟出例外，
不讓缺少資料庫譯文的結果被當成正常成品。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from translation_tool.translation_db import (
    history_archive,
    protected_entries,
    source_priority,
)
from translation_tool.translation_db.repository import TranslationDB
from translation_tool.translation_db.schema import (
    CUSTOM_SOURCE_BASE,
    DB_BUSY,
    DB_EMPTY,
    DB_FOREIGN,
    DB_INCOMPLETE,
    DB_NEWER,
    DB_UNREADABLE,
    DB_VALID,
    DEFAULT_PRIORITY,
    DatabaseUnavailableError,
    classify_database,
    inspect_database,
    sqlite_error_kind,
    unusable_database_reason,
)
from translation_tool.translation_db.source_catalog import (
    DEFAULT_SOURCE_CATALOG,
    SourceCatalog,
)
from translation_tool.translation_db.source_references import referenced_source_codes
from translation_tool.utils.app_paths import legacy_file
from translation_tool.utils.cache_registry import register_cache
from translation_tool.utils.cancellation import raise_if_cancelled
from translation_tool.utils.log_unit import log_info, log_warning
from translation_tool.utils.path_text import normalize_path_text, strip_path_quotes

DEFAULT_DB_FILE = "mod_translation.db"
DB_MISSING = "missing"  # 設定的資料庫檔案不見了
BUSY_WAIT_SEC = 30.0  # 產生成品前等待資料庫空出來的總時間
BUSY_RETRY_SEC = 0.5


@dataclass(frozen=True)
class DbSettings:
    """``translation_db`` 設定的快照。"""

    enabled: bool = True
    merge_enabled: bool = (
        True  # 語系合併是否以資料庫補譯（與機器翻譯的 enabled 各自獨立）
    )
    path: str = ""  # 空白 = 資料目錄內的預設檔名；首次建立資料庫時會寫入實際路徑
    version: str = ""
    cross_version: bool = True
    write_back: bool = True
    sync_manual: bool = True
    priority: tuple[int, ...] = DEFAULT_PRIORITY  # 實際使用的順序：資料庫已儲存的優先
    priority_lines: tuple[
        str, ...
    ] = ()  # 設定裡「來源優先順序」輸入的名稱（含新增的自訂來源）
    zip_source: int | None = None  # 翻譯 ZIP 匯入時，「譯文來源標記」的預設來源
    source_catalog: SourceCatalog = field(
        default_factory=lambda: DEFAULT_SOURCE_CATALOG
    )

    @property
    def usable(self) -> bool:
        """已啟用且指定了遊戲版本（沒有版本無法判斷寫回哪一版）。"""
        return self.enabled and bool(self.version.strip())

    @property
    def configured_priority(self) -> tuple[int, ...]:
        """設定檔要求的來源優先序；套用到資料庫之前可能和 ``priority`` 不同。"""
        registry = dict(self.source_catalog.custom_sources)
        return source_priority.keep_custom_codes(
            parse_priority(self.priority_lines, registry), self.priority
        )

    def resolved_path(self) -> Path:
        from translation_tool.utils.config_manager import resolve_project_path

        path = resolve_project_path(self.path or DEFAULT_DB_FILE)
        # 填的是資料夾：使用該資料夾內的預設檔名。頁面建構與開始任務都會呼叫，
        # 所以讀不到檔案狀態時（``Path.is_dir()`` 會丟例外）照原路徑回傳，由開啟時說明原因
        return path / DEFAULT_DB_FILE if os.path.isdir(path) else path

    def real_path(self) -> Path:
        """任務快照固定的實際檔案位置（解析符號連結）；循環連結也不丟例外，由開啟時說明原因。"""
        return Path(os.path.realpath(self.resolved_path()))


# 路徑文字整理共用 utils.path_text（資料庫路徑、各頁路徑欄位、路徑解析同一套規則）
normalize_db_path = normalize_path_text
strip_quotes = strip_path_quotes


def describe_db_path(path_text: object) -> tuple[str, str, Path]:
    """檢查使用者填的資料庫路徑，回傳 ``(等級, 說明, 實際檔案路徑)``。

    等級：``ok`` 找到可用的資料庫／``info`` 檔案尚未建立但位置可用／``warn`` 有問題。
    輸入欄位邊打邊呼叫（唯讀檢查，不會建立或修改任何檔案）。
    """
    settings = DbSettings(path=normalize_db_path(path_text))
    path = settings.resolved_path()
    blank = not settings.path
    if path.is_file():
        check = inspect_database(path)
        kind = check.kind
        if kind == DB_FOREIGN:
            return (
                "warn",
                f"檔案存在，但不是 Mod 翻譯資料庫（為避免污染不會使用）：{path}",
                path,
            )
        if kind == DB_NEWER:
            return "warn", f"資料庫版本比本程式新，請更新程式後再使用：{path}", path
        if check.reason:
            return "warn", f"{check.reason}：{path}", path
        return "ok", f"✓ 找到資料庫：{path}", path
    old = legacy_file(path)
    if old is not None:
        return (
            "warn",
            f"安裝資料夾裡有舊版的資料庫，程式不會自動搬移：{old}；"
            + "要繼續使用，請把這個路徑填進「資料庫檔案」並儲存",
            path,
        )
    if blank:
        return "info", f"空白：使用資料目錄內的預設位置（尚未建立）：{path}", path
    if not path.parent.is_dir():
        return "warn", f"找不到這個檔案，連資料夾也不存在：{path.parent}", path
    return "warn", f"找不到資料庫檔案（資料夾存在）：{path}", path


MAX_SOURCE_NAME = 30


def clean_source_names(names: Any) -> list[str]:
    """整理使用者輸入的來源名稱：去前後空白、略過空行與重複、限制長度。"""
    out: list[str] = []
    for raw in names or []:
        name = str(raw).strip()[:MAX_SOURCE_NAME]
        if name and name not in out:
            out.append(name)
    return out


# 檔案簽章與登錄的自訂來源、儲存的優先序；設定每次被讀取都會用到，資料庫沒變動就不重新開檔
_registry_cache: dict[
    Path, tuple[tuple, dict[str, int], source_priority.StoredPriority]
] = {}


def clear_registry_cache() -> None:
    """清除自訂來源登錄表的檔案簽章快取。"""
    _registry_cache.clear()


register_cache("translation_db.settings.registry", clear_registry_cache)


def _file_signature(path: Path) -> tuple:
    """資料庫檔（含 WAL）的修改時間、大小與檔案編號；登錄表只在寫入或換檔時才會變。"""
    sig = []
    for candidate in (path, path.with_name(path.name + "-wal")):
        try:
            st = candidate.stat()
            sig.append((st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino))
        except OSError:
            sig.append(None)
    return tuple(sig)


def read_custom_sources(path: Path) -> dict[str, int]:
    """讀取資料庫登錄的自訂來源 ``{名稱: 代碼}``（唯讀；檔案不存在或讀不到回傳空）。"""
    return _read_source_state(path)[0]


def read_stored_priority(path: Path) -> source_priority.StoredPriority:
    """讀取資料庫目前使用的來源優先序（唯讀）；沒有檔案或讀不到時 ``exists`` 為假。"""
    return _read_source_state(path)[1]


def _read_source_state(
    path: Path,
) -> tuple[dict[str, int], source_priority.StoredPriority]:
    if not os.path.isfile(path):  # 讀不到狀態時不丟例外
        return {}, source_priority.parse(None)
    sig = _file_signature(path)
    cached = _registry_cache.get(path)
    if cached is None or cached[0] != sig:
        cached = (sig, *_read_source_state_uncached(path))
        _registry_cache[path] = cached
    return dict(cached[1]), cached[2]


def _read_source_state_uncached(
    path: Path,
) -> tuple[dict[str, int], source_priority.StoredPriority]:
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='custom_sources'"
            ).fetchone()
            stored = source_priority.read(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}, source_priority.parse(None)
    try:
        data = json.loads((row[0] if row else "") or "{}")
        registry = {str(k): int(v) for k, v in data.items() if isinstance(v, int)}
    except (ValueError, AttributeError):
        registry = {}
    return registry, stored


def _write_refusal(conn: sqlite3.Connection, path: Path) -> str:
    """直接改寫來源設定前的檢查，與可寫開啟相同。"""
    # 封存異常時無法確認歷史還引用哪些來源
    blocked = history_archive.refusal(conn) or protected_entries.refusal(conn, path)
    if blocked:
        return blocked
    stored = source_priority.read(conn)
    return stored.problem if stored.exists else ""


def ensure_custom_sources(path: Path, names: list[str]) -> dict[str, int]:
    """把還沒登錄的新名稱登錄為自訂來源（配發新代碼，寫入資料庫 meta）；回傳完整登錄表。

    只在使用者儲存設定或建立資料庫時呼叫，讀取設定不會登錄。只處理「本功能的資料庫」；名稱與內建來源
    同名者沿用內建代碼，不另外配發。新代碼同時接在資料庫優先序的最後，這時還沒有任何資料使用它，
    所以不會改變生效譯文。
    """
    registry = read_custom_sources(path)
    catalog = SourceCatalog.from_registry(registry)
    new = []
    for name in clean_source_names(names):
        if catalog.resolve(name) is not None:
            continue
        if name.startswith(("builtin:", "custom:")):
            continue
        new.append(name)
    if not new or not path.is_file() or classify_database(path) != DB_VALID:
        return registry
    try:
        conn = sqlite3.connect(path, timeout=5)
        try:
            conn.execute("BEGIN IMMEDIATE")
            blocked = _write_refusal(conn, path)
            if blocked:
                raise ValueError(blocked)
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'custom_sources'"
            ).fetchone()
            registry = (
                {str(k): int(v) for k, v in json.loads(row[0]).items()} if row else {}
            )
            # 登錄已遺失但資料仍引用的代碼也不能配給新名稱，否則舊資料會被當成新來源
            taken = {*registry.values(), *referenced_source_codes(conn)}
            next_code = max(taken | {CUSTOM_SOURCE_BASE - 1}) + 1
            for name in new:
                if name not in registry:
                    registry[name] = next_code
                    next_code += 1
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('custom_sources', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(registry, ensure_ascii=False),),
            )
            stored = source_priority.read(conn)
            if stored.codes:
                source_priority.write(
                    conn,
                    source_priority.keep_custom_codes(stored.codes, registry.values()),
                    f"登錄自訂來源：{'、'.join(new)}",
                    changes=0,
                )
            conn.commit()
        finally:
            conn.close()
        log_info(f"📚 新增自訂來源：{'、'.join(new)}")
    except (sqlite3.Error, ValueError) as exc:
        log_warning(f"⚠️ 無法登錄自訂來源 {new}：{exc!r}")
        return read_custom_sources(path)
    return registry


def _zip_source_codes(registry: dict[str, int]) -> set[int]:
    """設定檔 ``zip_source`` 指到的來源代碼（ZIP 匯入預設來源，視為仍在使用）。"""
    from translation_tool.utils.config_manager import load_config

    try:
        value = (load_config().get("translation_db") or {}).get("zip_source")
    except (OSError, ValueError, AttributeError):
        return set()
    code = SourceCatalog.from_registry(registry).resolve(value)
    return {int(code)} if code is not None else set()


def prune_unused_custom_sources(path: Path) -> tuple[list[str], list[str]]:
    """從資料庫登錄移除沒有任何資料引用的自訂來源；回傳 ``(已移除, 仍在使用)`` 名稱。

    只改 ``meta`` 裡的登錄與優先序，不動翻譯資料。引用檢查涵蓋譯文、
    其他原文、歷史、封存與可還原的批次快照（見 ``source_references``）；被引用的來源一律保留。移除前的登錄表另存在
    ``meta.custom_sources_pruned``，需要時可手動還原。
    """
    registry = read_custom_sources(path)
    if not registry or classify_database(path) != DB_VALID:
        return [], []
    conn = sqlite3.connect(path, timeout=5)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'custom_sources'"
        ).fetchone()
        registry = (
            {str(k): int(v) for k, v in json.loads(row[0]).items()} if row else {}
        )
        blocked = _write_refusal(conn, path)
        if blocked:
            raise ValueError(blocked)
        used = referenced_source_codes(conn) | _zip_source_codes(registry)
        removed = [n for n, code in registry.items() if code not in used]
        kept = [n for n, code in registry.items() if code in used]
        if removed:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('custom_sources_pruned', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(registry, ensure_ascii=False),),
            )
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'custom_sources'",
                (
                    json.dumps(
                        {n: c for n, c in registry.items() if n in kept},
                        ensure_ascii=False,
                    ),
                ),
            )
            gone = {registry[name] for name in removed}
            stored = source_priority.read(conn)
            if stored.codes:
                source_priority.write(
                    conn,
                    tuple(code for code in stored.codes if code not in gone),
                    f"移除未使用的自訂來源：{'、'.join(removed)}",
                    changes=0,
                )
        conn.commit()
    except (sqlite3.Error, ValueError) as exc:
        conn.rollback()
        log_warning(f"⚠️ 無法清除未使用的自訂來源：{exc!r}")
        return [], []
    finally:
        conn.close()
    if removed:
        log_info(f"📚 已移除未使用的自訂來源：{'、'.join(removed)}")
    return removed, kept


def preview_new_source_names(text: str) -> tuple[list[str], list[str]]:
    """設定頁輸入框的即時預覽：``(已存在, 將新增)`` 的來源名稱（只讀，不登錄）。"""
    registry = read_custom_sources(configured_db_path())
    return split_new_source_names(text.splitlines(), registry)


def configured_db_path(config: dict | None = None) -> Path:
    """設定檔指定的資料庫路徑；只讀，不會登錄任何自訂來源。"""
    if config is None:
        from translation_tool.utils.config_manager import load_config

        config = load_config()
    cfg = config.get("translation_db", {}) or {}
    return DbSettings(path=normalize_db_path(cfg.get("path"))).resolved_path()


def forget_priority_lines(gone: set[str]) -> bool:
    """把已儲存設定的來源優先順序中指向 ``gone`` 的行拿掉；有改動才寫檔。

    清除自訂來源後若設定檔仍留著那些名稱，下次載入設定會把它們重新登錄回來。
    """
    from translation_tool.utils.config_manager import load_config, save_config

    config = load_config()
    cfg = config.get("translation_db") or {}
    lines = cfg.get("priority")
    if not isinstance(lines, list):
        return False

    def points_to(line: object) -> bool:
        text = str(line).strip()
        name, sep, _code = text.partition("（自訂 #")
        return text in gone or (bool(sep) and name in gone)

    kept = [line for line in lines if not points_to(line)]
    if len(kept) == len(lines):
        return False
    cfg["priority"] = kept
    config["translation_db"] = cfg
    return save_config(config)


def parse_priority(names: Any, custom: dict[str, int] | None = None) -> tuple[int, ...]:
    """把來源名稱清單轉成代碼優先序。

    名稱對得上內建來源或已登錄的自訂來源（``custom``）才有效；
    沒列出的內建來源依預設順序、沒列出的自訂來源依代碼順序接在後面。
    """
    catalog = SourceCatalog.from_registry(custom)
    order: list[int] = []
    for name in clean_source_names(names):
        code = catalog.resolve(name)
        if code is not None and code not in order:
            order.append(code)
    order.extend(c for c in DEFAULT_PRIORITY if c not in order)
    order.extend(c for c in sorted((custom or {}).values()) if c not in order)
    return tuple(order)


def serialize_priority_lines(
    names: Any, catalog: SourceCatalog = DEFAULT_SOURCE_CATALOG
) -> list[str]:
    """Persist known source names as stable identity tokens and retain new names.

    Unregistered plain names remain intact until a database can assign their
    database-local custom code. Known names, including a display-name collision,
    are serialized unambiguously before they are written to config.
    """
    serialized: list[str] = []
    seen_codes: set[int] = set()
    for name in clean_source_names(names):
        code = catalog.resolve(name)
        if code is not None:
            code = catalog.canonical_code(code)
        if code is None:
            if name not in serialized:
                serialized.append(name)
            continue
        if code not in seen_codes:
            serialized.append(catalog.token_for(code))
            seen_codes.add(code)
    return serialized


def split_new_source_names(
    names: Any, registry: dict[str, int] | None = None
) -> tuple[list[str], list[str]]:
    """輸入的名稱分成 ``(已存在, 將新增)``；供設定頁即時提示。"""
    catalog = SourceCatalog.from_registry(registry)
    cleaned = clean_source_names(names)
    known = [n for n in cleaned if catalog.resolve(n) is not None]
    new = [
        n
        for n in cleaned
        if catalog.resolve(n) is None and not n.startswith(("builtin:", "custom:"))
    ]
    return known, new


def load_db_settings(config: dict | None = None) -> DbSettings:
    """由設定檔建立 ``DbSettings``（缺欄位用預設）；只讀取，不改資料庫。

    ``priority`` 沿用資料庫已儲存的順序；還沒有資料庫，或紀錄無法解讀時才用設定檔的順序。
    """
    if config is None:
        from translation_tool.utils.config_manager import load_config

        config = load_config()
    cfg = config.get("translation_db", {}) or {}
    path = normalize_db_path(cfg.get("path"))
    lines = tuple(clean_source_names(cfg.get("priority")))
    registry, stored = _read_source_state(DbSettings(path=path).resolved_path())
    catalog = SourceCatalog.from_registry(registry)
    return DbSettings(
        enabled=bool(cfg.get("enabled", True)),
        merge_enabled=bool(cfg.get("merge_enabled", True)),
        path=path,
        version=str(cfg.get("version") or "").strip(),
        cross_version=bool(cfg.get("cross_version", True)),
        write_back=bool(cfg.get("write_back", True)),
        sync_manual=bool(cfg.get("sync_manual", True)),
        priority=stored.codes or parse_priority(lines, registry),
        priority_lines=lines,
        zip_source=catalog.resolve(cfg.get("zip_source")),
        source_catalog=catalog,
    )


_open_lock = threading.Lock()


def database_problem(settings: DbSettings) -> str:
    """設定的資料庫檔案「存在但不能用」的原因（正常或尚未建立回傳空字串）。

    供介面顯示：開不起來時不能讓使用者看到「尚未建立資料庫」而去重新掃描
    （掃描一樣會被拒絕，還會誤以為是自己操作錯誤）。
    """
    path = settings.resolved_path()
    if not path.is_file():
        return ""
    check = inspect_database(path)
    kind = check.kind
    if kind == DB_FOREIGN:
        return f"設定的檔案不是 Mod 翻譯資料庫（為避免污染不會使用）：{path}。請到設定頁改用其他路徑。"
    if kind == DB_NEWER:
        return f"資料庫版本比本程式新，請更新程式後再使用：{path}"
    return f"{check.reason}：{path}" if check.reason else ""


def refuse_incomplete_database(settings: DbSettings) -> None:
    """已啟用資料庫但這次用不到（沒有目標版本）時，結構不完整仍要停止，不能當成沒有資料庫。"""
    path = settings.resolved_path()
    if not path.is_file():
        return
    check = inspect_database(path)
    if check.kind == DB_INCOMPLETE:
        raise DatabaseUnavailableError(f"{check.reason}：{path}", check.kind)


def missing_database_problem(settings: DbSettings) -> str:
    """設定的資料庫檔案應該存在卻找不到的說明；還沒建立過資料庫時回傳空字串。

    使用者指定了其他位置，或曾經建立過（建立時會把路徑寫進設定），檔案就應該存在。
    """
    path = settings.resolved_path()
    if path.is_file() or not settings.path.strip():
        return ""
    # 工作快照會把空白路徑換成預設位置，要看設定檔才知道有沒有建立過
    at_default = settings.real_path() == DbSettings().real_path()
    if at_default and not load_db_settings().path.strip():
        return ""
    return (
        f"找不到設定的資料庫檔案：{path}。請更正路徑、到「Mod 資料庫」掃描匯入建立，"
        "或關閉這個步驟的資料庫選項"
    )


def remember_db_path(settings: DbSettings, path: Path) -> bool:
    """設定的資料庫路徑是空白時，把實際建立的路徑寫進 config.json（設定頁會顯示）。

    只在路徑空白時寫入，不會覆蓋使用者自己填的路徑；寫入失敗不影響資料庫本身。
    """
    if settings.path.strip():
        return False
    try:
        from translation_tool.utils.config_manager import load_config, save_config

        config = load_config()
        block = config.setdefault("translation_db", {})
        if str(block.get("path") or "").strip():
            return False
        block["path"] = str(path)
        if save_config(config):
            log_info(f"📚 已把資料庫路徑寫入設定：{path}")
            return True
    except Exception as exc:  # noqa: BLE001 - 寫設定失敗不應中斷建立資料庫
        log_warning(f"⚠️ 無法把資料庫路徑寫入設定：{exc!r}")
    return False


def open_db(
    settings: DbSettings,
    *,
    create: bool = False,
    readonly: bool = False,
    sync_priority: bool | None = None,
) -> TranslationDB | None:
    """開啟設定指定的資料庫。

    ``create=False``（翻譯流程）：檔案不存在就回傳 None，不會憑空建立。
    ``create=True``（掃描／介面）：不存在則建立。
    ``readonly=True``（純查詢流程）：使用 SQLite 唯讀連線。
    ``sync_priority=False`` 可供使用固定任務快照、但仍需寫回資料的流程使用：讀取時依快照的優先序。
    既有資料庫已儲存的優先序不會因為開啟而改變；設定要求的順序不同時只記錄提醒，由使用者在設定頁套用。
    """
    path = settings.resolved_path()
    try:
        return _open_db(
            settings, create=create, readonly=readonly, sync_priority=sync_priority
        )
    except _InvalidOpenRequest:
        raise
    except Exception as exc:  # noqa: BLE001 - 資料庫問題不應中斷介面
        log_warning(f"⚠️ 預翻譯資料庫無法開啟，已略過：{path}（{exc!r}）")
        return None


def open_db_for_output(
    settings: DbSettings,
    *,
    create: bool = False,
    readonly: bool = False,
    sync_priority: bool | None = None,
) -> TranslationDB | None:
    """會產生成品的流程開啟資料庫；參數與 :func:`open_db` 相同，不能用時丟出例外。

    只有從未建立過資料庫時回傳 ``None``。被占用時最多等 30 秒並可取消；檔案不見、損壞、
    版本太新或讀不到時丟出 :class:`DatabaseUnavailableError`，因為缺少資料庫譯文的成品
    看起來像正常完成，之後會蓋過完整的成品。
    """
    path = settings.resolved_path()
    problem = missing_database_problem(settings)
    if problem:
        raise DatabaseUnavailableError(problem, DB_MISSING)
    deadline = time.monotonic() + BUSY_WAIT_SEC
    waiting = False
    while True:
        raise_if_cancelled()
        try:
            db = _open_db(
                settings, create=create, readonly=readonly, sync_priority=sync_priority
            )
            if db is None:
                _require_absent(path)
                problem = missing_database_problem(settings)
                if problem:  # 開始檢查之後才被移走
                    raise DatabaseUnavailableError(problem, DB_MISSING)
            return db
        except _InvalidOpenRequest:
            raise
        except (sqlite3.Error, OSError, ValueError) as exc:
            error = _unavailable_error(path, exc)
            if error.kind != DB_BUSY or time.monotonic() >= deadline:
                raise error from exc
        if not waiting:
            waiting = True
            log_warning(f"⏳ 資料庫被占用，最多等待 {BUSY_WAIT_SEC:.0f} 秒：{path}")
        time.sleep(BUSY_RETRY_SEC)


def query_db[T](settings: DbSettings, read: Callable[[TranslationDB], T]) -> T | None:
    """以唯讀連線查詢一次；只有資料庫檔案不存在時回傳 ``None``。

    頁面在介面執行緒呼叫：不建立、不升級，也不會改用可寫方式重試。受支援的舊版資料庫可以直接查詢，
    升級留給真正要寫入的流程。被占用、損壞、結構不完整或查詢失敗時丟出
    :class:`DatabaseUnavailableError`，讓畫面說明原因，不會誤顯示成「尚未建立」。
    """
    path = Path(settings.path or DEFAULT_DB_FILE)
    try:
        path = settings.resolved_path()
        if _is_absent(path):
            log_info(f"📚 預翻譯資料庫尚未建立（{path}），已略過")
            return None
        db = _open_db(settings, create=False, readonly=True, sync_priority=None)
        if db is not None:
            with closing(db):
                return read(db)
        _require_absent(path)  # 確認存在之後才被移走
        return None
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _unavailable_error(path, exc) from exc


def _is_absent(path: Path) -> bool:
    """檔案是否確實不存在；``is_file()`` 會把部分權限或磁碟錯誤也當成不存在，這裡原樣丟出。"""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


def _require_absent(path: Path) -> None:
    """``_open_db`` 沒有開啟檔案時，確認是真的不存在；否則丟出例外。"""
    if not _is_absent(path):
        raise OSError("檔案存在，但讀不到它的狀態或不是一般檔案")


def _unavailable_error(path: Path, exc: Exception) -> DatabaseUnavailableError:
    """把開啟失敗的原因轉成可以顯示的錯誤。"""
    if isinstance(exc, DatabaseUnavailableError):
        return exc
    kind = sqlite_error_kind(exc)
    if kind is not None:
        return DatabaseUnavailableError(
            f"{unusable_database_reason(kind)}：{path}", kind
        )
    return DatabaseUnavailableError(f"資料庫無法開啟：{path}（{exc}）", DB_UNREADABLE)


class _InvalidOpenRequest(ValueError):
    """呼叫端傳入互相矛盾的開啟方式。"""


def _open_db(
    settings: DbSettings,
    *,
    create: bool,
    readonly: bool,
    sync_priority: bool | None,
) -> TranslationDB | None:
    """開啟資料庫；沒有檔案且不建立時回傳 ``None``，其他失敗原樣丟出。"""
    if readonly and create:
        raise _InvalidOpenRequest("唯讀資料庫不可同時要求建立")
    if readonly and sync_priority:
        raise _InvalidOpenRequest("唯讀資料庫不可同步來源優先序")
    path = settings.resolved_path()
    with _open_lock:
        if not path.is_file() and not create:
            log_info(f"📚 預翻譯資料庫尚未建立（{path}），已略過")
            return None
        existed = path.is_file()
        initialize_priority = create and (
            not existed or classify_database(path) == DB_EMPTY
        )
        should_sync_priority = (
            (not readonly) if sync_priority is None else sync_priority
        )
        # 對新資料庫，meta.priority 尚無既有全域設定可保護，必須寫入初始值。
        should_sync_priority = should_sync_priority or initialize_priority
        if existed and not initialize_priority:
            _remind_unapplied_priority(settings, path)
        db = TranslationDB(
            path,
            priority=settings.priority,
            readonly=readonly,
            create=create,
            sync_priority=should_sync_priority,
        )
        if create and not existed and path.is_file():
            remember_db_path(settings, path)
            # 資料庫剛建立：設定裡輸入的新名稱現在才能登錄成自訂來源
            registry = ensure_custom_sources(path, list(settings.priority_lines))
            if registry:
                db.set_priority(
                    parse_priority(settings.priority_lines, registry),
                    reason="建立資料庫",
                )
        return db


_reminded: set[tuple[Path, tuple[int, ...], tuple[int, ...]]] = set()


def _remind_unapplied_priority(settings: DbSettings, path: Path) -> None:
    """設定的來源優先序和資料庫不同時記錄一次提醒；同一個差異不重複。"""
    stored = read_stored_priority(path).codes
    wanted = settings.configured_priority
    key = (path, stored, wanted)
    unknown = source_priority.unknown_codes(
        stored, settings.source_catalog.custom_codes
    )
    if unknown and (path, stored, unknown) not in _reminded:
        _reminded.add((path, stored, unknown))
        log_warning(f"⚠️ 資料庫的來源優先順序含有未登錄的來源代碼 {unknown}，已保留原值")
    if not settings.priority_lines or not stored or stored == wanted:
        return
    if key not in _reminded:
        _reminded.add(key)
        log_warning(
            "⚠️ 設定的來源優先順序和資料庫目前使用的不同，沿用資料庫的順序；"
            "要改用設定的順序，請到設定頁預覽並套用"
        )
