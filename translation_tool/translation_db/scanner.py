"""scanner.py

掃描 mods 資料夾中的 jar（或翻譯 ZIP），讀出語言檔（lang）與 Patchouli 書籍，寫入資料庫。

- 以 ``zipfile`` 直接讀 jar，沿用 ``zip_safety`` 的大小與成員數預算（防 ZIP bomb）。
- 內嵌 jar（``META-INF/jarjar``、``META-INF/jars``）會遞迴掃描，最多 3 層。
- 支援 JSON 與舊版 ``key=value`` `.lang` 格式；同一語系同時存在時，依既有優先規則選擇來源。
- 沒有繁中、只有簡中時，以 OpenCC（s2twp）轉換後標記為「簡中轉繁」。
- 大量 jar 以行程池並行讀取（見 ``scan_pool``），寫入資料庫在呼叫端執行緒進行（SQLite 單一寫入者），
  每累積一批才提交一次交易。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import tempfile
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from translation_tool.core.book_dirs import find_book_dir_index
from translation_tool.core.book_formats import is_neutral_pages_candidate
from translation_tool.core.guide_blocks import (
    extract_guide_blocks,
    extract_meta_entries,
    has_translatable_text,
)
from translation_tool.core.lang_codec import parse_lang_text
from translation_tool.core.lang_merge_dict import contains_cjk
from translation_tool.core.lm_config_rules import is_translatable_field
from translation_tool.core.modonomicon_literals import (
    collect_mod_literals,
    main_lang_mod_id,
)
from translation_tool.core.neutral_book_json import load_neutral_book_json
from translation_tool.core.patchouli_compat import (
    find_patchouli_marker_issue,
    find_patchouli_mismatch,
)
from translation_tool.core.patchouli_semantics import (
    PatchouliContext,
    PatchouliSemantic,
    context_from_archive_documents,
    context_from_metadata,
    iter_patchouli_semantics,
)
from translation_tool.core.text_sniffer import (
    advancement_texts,
    raw_english_fallback_allowed,
)
from translation_tool.core.translatable_extractor import extract_translatables
from translation_tool.translation_db.cleanup import entry_cleanup_category
from translation_tool.translation_db.identity import (
    FileIdentity,
    classify_member,
    get_by_path,
    patchouli_dir_names,
)
from translation_tool.translation_db.lang_short_text_rescue import rescued_lang_values
from translation_tool.translation_db.models import IngestStats, ScanItem
from translation_tool.translation_db.pack_archive import (
    extract_pack_members,
    is_pack_source_member,
    zip_pack_scope,
)
from translation_tool.translation_db.pack_scope_match import (
    AdoptedItems,
    carries_translation,
    keep_existing_originals,
    locale_only_items,
    match_existing_scope,
    restrict_to_scope,
)
from translation_tool.translation_db.pack_sources import (
    PackScanResult,
    discover_pack_roots,
    scan_pack_sources,
)
from translation_tool.translation_db.repository import TranslationDB
from translation_tool.translation_db.scan_ingest import (
    PreviewIngestTarget,
    preview_ingest_many,
)
from translation_tool.translation_db.scan_pool import replay_logs, scan_executor
from translation_tool.translation_db.schema import (
    KIND_ADVANCEMENT,
    KIND_GUIDE,
    SRC_CUSTOM,
)
from translation_tool.translation_db.sniff_groups import sniffed_groups_detailed
from translation_tool.utils.bounded_executor import bounded_as_completed
from translation_tool.utils.config_manager import load_config
from translation_tool.utils.log_unit import log_info, log_warning
from translation_tool.utils.nested_archive import (
    walk_nested_archives,
)
from translation_tool.utils.safe_json_loader import loads_game_json
from translation_tool.utils.text_processor import (
    ReplaceRules,
    apply_replace_rules,
    load_replace_rules,
    recursive_translate_dict,
)
from translation_tool.utils.zip_safety import (
    MAX_FILE_BYTES,
    ArchiveBudgetError,
    ZipReadBudget,
    ZipSizeError,
    read_limited,
)

NESTED_DIRS = ("META-INF/jarjar/", "META-INF/jars/")
# 書籍檔的「命名空間資源 ID」（如 patchouli:basics）是引用不是文字；直接匯入時只跳過這一種結構值
_RESOURCE_ID = re.compile(r"^#?[a-z0-9_.-]+:[a-z0-9_./-]+$")
MAX_NESTED_DEPTH = 3
_PATCHOULI_LOCALES = frozenset({"en_us", "zh_tw", "zh_cn"})
_MAX_PATCHOULI_CONTEXT_FILES = 256
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScanOptions:
    """掃描選項。"""

    version: str
    read_jar_translations: bool = True
    convert_cn: bool = True
    scan_nested: bool = True
    include_patchouli: bool = True
    dry_run: bool = False  # 只讀 jar 並統計，不寫入資料庫
    apply_rules: bool = True  # 與語系合併相同：對 jar 自帶譯文套用「替換規則」
    rules: Any = field(default=(), compare=False, repr=False)  # 載入後的替換規則
    clean_english: bool = True  # 關閉＝放寬文字篩選，但仍排除結構值
    translated: bool = False  # 來源是已翻譯的內容（翻譯 ZIP）：zh_tw 不判讀、直接匯入
    translation_source: int = SRC_CUSTOM  # translated 時，zh_tw 的來源代碼
    include_pack_content: bool = True  # instance 根目錄下的 KubeJS／FTB Quests
    # 單一翻譯 ZIP 由模組包掃描器抽出 KubeJS 語系時，一般 ZIP 掃描略過同一批成員
    exclude_kubejs_pack_lang: bool = False
    reuse_reviewed: bool = True  # 匯入後沿用其他版本已審核的相同譯文


@dataclass
class JarResult:
    """單一 jar 的讀取結果（尚未寫入資料庫）。"""

    name: str
    items: list[ScanItem] = field(default_factory=list)
    nested_jars: int = 0
    skipped_nested: int = 0  # 損毀或過大而略過的內嵌 jar（不影響其餘內容）
    truncated_nested: int = 0  # 到達安全深度上限而未再走訪的內嵌 jar
    sniff_incomplete: bool = False  # Book sniff 預算耗盡，僅完成部分候選判斷
    error: str = ""  # 有值＝這個 archive 讀取失敗：items 會被清空，整包不寫入資料庫
    cancelled: bool = False
    notes: list[str] = field(default_factory=list)  # 略過內嵌 jar 的原因（供日誌顯示）
    invalid_books: list[str] = field(default_factory=list)
    # 判斷內嵌 jar 時讀不到的服務檔或載入類別：可能有內嵌模組沒被找到
    loader_unchecked: list[str] = field(default_factory=list)
    unparsed_lang: list[str] = field(default_factory=list)  # 存在但無法解析的語系檔
    unchecked_lang: list[str] = field(
        default_factory=list
    )  # 沒有英文且未能檢查的語系檔
    # 非 entry 的來源處置；保留結構化資料，避免只能從人類日誌反推遺漏。
    issues: list[dict[str, str]] = field(default_factory=list)
    logs: list[tuple[int, str]] = field(
        default_factory=list
    )  # 行程池 worker 收集的日誌

    @property
    def has_lang(self) -> bool:
        return bool(self.items)


@dataclass
class ScanReport:
    """整次掃描的彙總。"""

    version: str
    jars_total: int = 0
    jars_with_lang: int = 0
    jars_without_lang: int = 0
    jars_failed: list[str] = field(default_factory=list)
    nested_jars: int = 0
    skipped_nested: int = 0
    truncated_nested: int = 0
    partial_jars: int = 0
    unparsed_lang: int = 0  # 存在但無法解析的語系檔數
    items_found: int = 0  # 讀到的項目數（預覽與實際掃描都會統計）
    pack_items_found: int = 0
    pack_files_seen: int = 0
    pack_sources: int = 0
    pack_references: int = 0
    pack_locale_fallbacks: dict[str, str] = field(default_factory=dict)
    pack_root: str = ""
    pack_root_candidates: list[str] = field(default_factory=list)
    pack_root_ambiguous: bool = False
    pack_source_breakdown: dict[str, dict[str, int]] = field(default_factory=dict)
    stats: IngestStats = field(default_factory=IngestStats)
    # 本次匯入交易實際新增的條目與新增譯文的條目（供匯入後的跨版本沿用界定範圍）
    touched_entry_ids: set[int] = field(default_factory=set, repr=False, compare=False)
    reuse_history_id: int | None = None  # 自動沿用的歷史編號，可整批復原
    reuse_applied: int = 0  # 沿用其他版本已審核譯文的筆數
    reuse_conflicts: int = 0  # 各版本已審核譯文不一致、未處理的筆數
    reuse_skipped_reviewed: int = 0  # 目標已審核而保留的筆數
    reuse_source_changed: int = 0  # 其他版本的原文不同、不自動沿用而留給差異審核的筆數
    reuse_quality_blocked: int = 0  # 參考譯文特殊字元與原文不一致、不自動沿用的筆數
    format_mismatch: int = (
        0  # 本次匯入的條目中，生效譯文與原文特殊字元不一致的筆數（只提示，仍照常匯入）
    )
    reuse_jar_english: int = (
        0  # ``reuse_applied`` 之中，原文不同但 jar 英文相同而沿用的筆數
    )
    issues: list[dict[str, str]] = field(default_factory=list)
    cancelled: bool = False
    dry_run: bool = False
    _issue_markers: set[tuple[str, ...]] = field(
        default_factory=set, init=False, repr=False
    )

    def add_issue(self, issue: dict[str, str]) -> None:
        """加入一筆去重後的內容處置紀錄。"""
        if not isinstance(issue, dict):
            return
        keys = ("source_archive", "source_member", "kind", "status", "reason")
        marker = tuple(str(issue.get(key, "")) for key in keys)
        if marker in self._issue_markers:
            return
        self._issue_markers.add(marker)
        self.issues.append(
            {str(key): str(value) for key, value in issue.items() if value is not None}
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "jars_total": self.jars_total,
            "jars_with_lang": self.jars_with_lang,
            "jars_without_lang": self.jars_without_lang,
            "jars_failed": len(self.jars_failed),
            "nested_jars": self.nested_jars,
            "skipped_nested": self.skipped_nested,
            "truncated_nested": self.truncated_nested,
            "partial_jars": self.partial_jars,
            "unparsed_lang": self.unparsed_lang,
            "items_found": self.items_found,
            "pack_items_found": self.pack_items_found,
            "pack_files_seen": self.pack_files_seen,
            "pack_sources": self.pack_sources,
            "pack_references": self.pack_references,
            "pack_locale_fallbacks": dict(sorted(self.pack_locale_fallbacks.items())),
            "pack_root": self.pack_root,
            "pack_root_candidates": list(self.pack_root_candidates),
            "pack_root_ambiguous": self.pack_root_ambiguous,
            "pack_source_breakdown": {
                source: dict(sorted(stats.items()))
                for source, stats in sorted(self.pack_source_breakdown.items())
            },
            "dry_run": self.dry_run,
            "new_entries": self.stats.new_entries,
            "existing": self.stats.existing,
            "added_translations": self.stats.added_translations,
            "en_changed": self.stats.en_changed,
            "adopted": self.stats.adopted,
            "reuse_history_id": self.reuse_history_id,
            "reuse_applied": self.reuse_applied,
            "reuse_conflicts": self.reuse_conflicts,
            "reuse_skipped_reviewed": self.reuse_skipped_reviewed,
            "reuse_source_changed": self.reuse_source_changed,
            "reuse_quality_blocked": self.reuse_quality_blocked,
            "format_mismatch": self.format_mismatch,
            "reuse_jar_english": self.reuse_jar_english,
            "cancelled": self.cancelled,
            "issue_count": len(self.issues),
            "issue_counts": dict(
                sorted(
                    Counter(
                        issue.get("status", "pending") for issue in self.issues
                    ).items()
                )
            ),
        }


def load_rules() -> list:
    """載入替換規則（與語系合併讀同一個檔案）；失敗回傳空清單。"""
    try:
        return load_replace_rules(
            load_config()
            .get("translator", {})
            .get("replace_rules_path", "replace_rules.json")
        )
    except Exception as exc:  # noqa: BLE001 - 規則檔問題不應讓掃描失敗，只是略過替換
        log_warning(f"載入替換規則失敗，略過替換：{exc!r}")
        return []


def make_converter(rules: list | None = None) -> Callable[[str], str]:
    """簡轉繁（OpenCC s2twp）後套用替換規則；與語系合併的 ``recursive_translate_dict`` 相同。"""
    active = rules.snapshot() if isinstance(rules, ReplaceRules) else list(rules or [])
    return lambda text: recursive_translate_dict(text, active)


# 單一成員讀取失敗（CRC 不符、加密、壓縮資料損毀）
_MEMBER_READ_ERRORS = (zipfile.BadZipFile, OSError, RuntimeError, zlib.error)


class ScanCancelled(Exception):
    """使用者取消掃描：在讀取解壓的下一個區塊就中止（不必等整個 jar 讀完）。"""


class _DualBudget:
    """同時計入「單一 archive 預算」與「整棵遞迴樹預算」，並在每次讀取時檢查取消。

    ``read_limited`` 只需要 ``begin_member`` / ``charge``，所以直接以相同介面包裝。
    樹預算讓巢狀 jar 重新取得的 archive 預算仍受總量約束（壓縮率高的內嵌 jar 不能放大總解壓量）。
    """

    def __init__(
        self,
        archive: ZipReadBudget,
        tree: ZipReadBudget,
        should_cancel: Callable[[], bool] | None,
    ) -> None:
        self._archive, self._tree, self._cancel = archive, tree, should_cancel

    def _check(self) -> None:
        if self._cancel is not None and self._cancel():
            raise ScanCancelled

    def begin_member(self, name: str, declared_size: int) -> None:
        self._check()
        self._tree.begin_member(name, declared_size)
        self._archive.begin_member(name, declared_size)

    def charge(self, nbytes: int, name: str) -> None:
        self._check()
        self._tree.charge(nbytes, name)
        self._archive.charge(nbytes, name)


def _new_budget(options: ScanOptions, label: str) -> ZipReadBudget:
    """翻譯 ZIP 可能含較多檔案，使用較寬鬆的預算。"""
    return (
        ZipReadBudget.for_pack(label)
        if options.translated
        else ZipReadBudget(label=label)
    )


def _new_tree_budget(options: ScanOptions, label: str) -> ZipReadBudget:
    """整棵遞迴樹（外層 + 所有內嵌 jar）共用的預算。"""
    return _new_budget(options, label)


def _load_json(data: bytes) -> dict | None:
    try:
        obj = loads_game_json(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def extract_all_strings(data: Any, *, is_lang: bool) -> dict[str, str]:
    """不判讀內容，取出全部字串值：``{JSON 路徑: 文字}``。

    lang 檔取頂層所有字串，加上巢狀的 ``text`` 與陣列裡的字串（和預設抽取規則收的結構相同，只是不篩選內容）；書籍檔沿用欄位名稱規則（``is_translatable_field``，只看欄位名、不看內容），
    避免把 ``type``、``id`` 之類的結構欄位也當成文字；書籍檔另外略過 ``namespace:id`` 形式的資源引用。
    """
    found: dict[str, str] = {}

    def walk(node: Any, base: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                path = f"{base}.{key}" if base else str(key)
                if isinstance(value, str):
                    if value.strip() and (
                        (is_lang and (not base or str(key) == "text"))
                        or (
                            not is_lang
                            and is_translatable_field(str(key))
                            and not _RESOURCE_ID.match(value.strip())
                        )
                    ):
                        found[path] = value
                else:
                    walk(value, path)
        elif isinstance(node, list):
            for idx, value in enumerate(node):
                path = f"{base}[{idx}]"
                if isinstance(value, str):
                    if value.strip():
                        found[path] = value
                else:
                    walk(value, path)

    walk(data, "")
    return found


def _lang_rank(member: str) -> int:
    """同一個語系有多個檔案時的取捨：新式 JSON 優先於舊式 ``.lang``，``assets`` 優先於 ``data``。"""
    return (
        (4 if member.lower().endswith(".lang") else 0)
        + (2 if member.startswith("data/") else 0)
        + (0 if member.rsplit("/", 1)[-1].lower() == member.rsplit("/", 1)[-1] else 1)
    )


def _group_members(
    names: Sequence[str], options: ScanOptions, dir_names: Sequence[str]
) -> dict[tuple[str, str, str], dict[str, str]]:
    """把成員依 ``(類型, 模組, 檔案鍵)`` 分組：``{lang: 成員路徑}``。

    一般語系與 KubeJS 語系分開收集，同一身分有一般語系時只用一般語系，避免一般 en_us
    和 KubeJS zh_tw 跨來源配對；沒有一般語系時才讀 KubeJS 語系。
    """
    families: dict[tuple[str, str, str], dict[bool, dict[str, str]]] = {}
    for name in names:
        if name.endswith("/"):
            continue
        if options.exclude_kubejs_pack_lang and _is_pack_extracted_kubejs_lang(name):
            # 這批成員由模組包掃描器處理；一般 ZIP 掃描再讀會變成重複的 KIND_LANG。
            continue
        ident: FileIdentity | None = classify_member(name, dir_names)
        if ident is None:
            continue
        if (
            ident.kind in ("patchouli", KIND_GUIDE, KIND_ADVANCEMENT)
            and not options.include_patchouli
        ):
            continue
        ident_key = (ident.kind, ident.mod_id, ident.file_key)
        family = families.setdefault(ident_key, {})
        members = family.setdefault(_is_kubejs_lang_member(name), {})
        previous = members.get(ident.lang)
        if previous is None or _lang_rank(name) < _lang_rank(previous):
            members[ident.lang] = name
    return {
        ident_key: family.get(False) or family.get(True, {})
        for ident_key, family in families.items()
    }


def _kubejs_lang_tail(member: str) -> tuple[str, ...] | None:
    """``kubejs/`` 之後的路徑片段；成員不在 ``kubejs/assets/<namespace>/lang/`` 下時回 ``None``。"""
    parts = tuple(part for part in member.replace("\\", "/").split("/") if part)
    for index, part in enumerate(parts):
        if part.casefold() != "kubejs":
            continue
        tail = parts[index + 1 :]
        if (
            len(tail) == 4
            and tail[0].casefold() == "assets"
            and tail[2].casefold() == "lang"
        ):
            return tail
    return None


def _is_kubejs_lang_member(member: str) -> bool:
    """成員是否為 KubeJS 的 ``assets/<namespace>/lang`` 語系檔。"""
    return _kubejs_lang_tail(member) is not None


def _is_pack_extracted_kubejs_lang(member: str) -> bool:
    """成員是否會被單一 ZIP 的模組包抽取器取出（KubeJS JSON 語系、在 wrapper 深度內）。

    抽取器不支援的成員（舊式 ``.lang``、超過 wrapper 深度）仍由一般 ZIP 掃描讀取，
    避免兩邊都略過而遺失。
    """
    tail = _kubejs_lang_tail(member)
    return (
        tail is not None
        and tail[3].casefold().endswith(".json")
        and is_pack_source_member(member)
    )


def _read_json_member(
    zf: zipfile.ZipFile, budget: ZipReadBudget, member: str | None
) -> dict | None:
    if member is None:
        return None
    raw = read_limited(zf, member, budget=budget)
    if member.lower().endswith(".lang"):
        return _load_legacy_lang(raw)
    if is_neutral_pages_candidate(member):
        try:
            return load_neutral_book_json(raw.decode("utf-8-sig"), member).data
        except (UnicodeDecodeError, ValueError, TypeError):
            return None
    return _load_json(raw)


def _patchouli_member_info(
    member: str, dir_names: Sequence[str]
) -> tuple[str, str, str] | None:
    """回傳 canonical book root、locale 與書本內相對路徑。

    Patchouli 的實際資源可以把 ``book.json`` 放在 ``data/<namespace>``，把
    entry/template 放在 ``assets/<namespace>``。``assets``／``data`` 是資源
    類型，不是 book identity 的一部分；canonical root 只保留 namespace、
    book directory 與 book name，讓兩邊共用 context。
    """

    parts = tuple(member.replace("\\", "/").split("/"))
    index = find_book_dir_index(parts, dir_names)
    if index is None or index == 0 or len(parts) <= index + 1:
        return None
    book_root = "/".join(parts[index - 1 : index + 2])
    tail = list(parts[index + 2 :])
    locale = "en_us"
    if tail and tail[0].lower() in _PATCHOULI_LOCALES:
        locale = tail.pop(0).lower()
    if not tail:
        return None
    return book_root, locale, "/".join(tail)


def _patchouli_contexts_for_archive(
    zf: zipfile.ZipFile,
    budget: ZipReadBudget,
    names: Sequence[str],
    dir_names: Sequence[str],
) -> dict[str, PatchouliContext]:
    """一次讀取 archive 內的 book.json/template，供所有 entry 共用。

    這裡只讀最多 256 個 template JSON，並沿用 archive 的 ZipReadBudget；不會
    為每一筆候選重新打開或掃描同一本 book。讀不到 context 時不阻斷掃描，
    分類器會把自訂欄位標成 unknown。
    """

    book_members: dict[str, str] = {}
    template_members: dict[str, dict[str, str]] = {}
    for name in names:
        if name.endswith("/"):
            continue
        member_info = _patchouli_member_info(name, dir_names)
        if member_info is None:
            continue
        root, _locale, relative = member_info
        lower = relative.lower()
        if lower == "book.json":
            book_members.setdefault(root, name)
            continue
        if lower.startswith("templates/") and lower.endswith(".json"):
            template_members.setdefault(root, {})[relative] = name

    contexts: dict[str, PatchouliContext] = {}
    roots = set(book_members) | set(template_members)
    for root in roots:
        book = None
        book_member = book_members.get(root)
        if book_member is not None:
            book = _read_json_member(zf, budget, book_member)
        templates: dict[str, dict] = {}
        for relative, member in list(template_members.get(root, {}).items())[
            :_MAX_PATCHOULI_CONTEXT_FILES
        ]:
            data = _read_json_member(zf, budget, member)
            if data is not None:
                templates[relative] = data
        contexts[root] = context_from_archive_documents(
            root,
            book_json=book,
            templates=templates,
            resolution_error=(
                "book.json_missing"
                if book_member is None
                else ("book.json_invalid" if book is None else "")
            ),
        )
    return contexts


def _patchouli_context_for_member(
    member: str | None,
    contexts: Mapping[str, PatchouliContext] | None,
    dir_names: Sequence[str],
) -> PatchouliContext | None:
    if member is None or not contexts:
        return None
    info = _patchouli_member_info(member, dir_names)
    if info is None:
        return None
    return contexts.get(info[0])


def _load_legacy_lang(data: bytes, *, keep_value_padding: bool = False) -> dict | None:
    """舊版 ``key=value`` 語言檔；與語系合併共用 ``parse_lang_text``（續行、註解、空白規則一致）。"""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return parse_lang_text(text, keep_value_padding=keep_value_padding) or None


def _read_member_with_padding(
    zf: zipfile.ZipFile,
    budget: ZipReadBudget,
    member: str | None,
    unparsed: list[str] | None = None,
) -> tuple[dict | None, dict | None]:
    """語言文件與短字串補回用的版本（只讀一次）。

    JSON 兩者相同；舊版 ``.lang`` 的補回版本保留值的前後空白。JSON 存在但無法解析時，
    成員路徑加入 ``unparsed``。
    """
    if member is None or not member.lower().endswith(".lang"):
        en = _read_json_member(zf, budget, member)
        if en is None and member is not None and unparsed is not None:
            unparsed.append(member)
        return en, en
    raw = read_limited(zf, member, budget=budget)
    return _load_legacy_lang(raw), _load_legacy_lang(raw, keep_value_padding=True)


# 只做檢查的讀取，整個 jar（含內嵌 jar）合計最多讀這麼多
_UNUSED_CHECK_BYTES = 32 * 1024 * 1024


@dataclass
class _LangDiagnostics:
    """一個 archive 的語系檔檢查結果；``budget`` 由整棵內嵌樹共用，和匯入的額度分開。"""

    budget: _DualBudget
    unparsed: list[str] = field(default_factory=list)  # 讀到了但不是有效 JSON
    unchecked: list[tuple[str, str]] = field(default_factory=list)  # 沒有讀到：原因


def _check_unused_translations(
    zf: zipfile.ZipFile, members: Mapping[str, str], found: _LangDiagnostics
) -> None:
    """沒有可用英文的語言檔組：譯文不會匯入，只檢查能不能解析，才能把壞檔一起列出。

    讀不到或超過檢查額度時只記錄，不影響同一個 jar 的其他內容。
    """
    for locale in ("zh_tw", "zh_cn"):
        member = members.get(locale)
        if member is None:
            continue
        try:
            _read_member_with_padding(zf, found.budget, member, found.unparsed)
        except (ZipSizeError, *_MEMBER_READ_ERRORS) as exc:
            found.unchecked.append((member, _reason(exc)))


def _with_padded_values(
    document: dict | None, padded: dict | None, keys: Mapping[str, str]
) -> dict | None:
    """``keys`` 中的鍵改用保留前後空白的值；JSON（兩者相同）或沒有補回時原樣回傳。"""
    if document is None or padded is None or padded is document or not keys:
        return document
    result = dict(document)
    for key in keys:
        value = padded.get(key)
        if isinstance(value, str):
            result[key] = value
    return result


def _drop_stale_book(zh: dict | None, en: dict, member: str | None) -> dict | None:
    """譯文檔和 en_us 格式不同時回傳 None（不採用），否則原樣回傳。"""
    if zh is None:
        return None
    reason = find_patchouli_mismatch(en, zh)
    if reason:
        log_info(f"[ModDB] 手冊譯文與 en_us 格式不同（{reason}），不匯入譯文：{member}")
        return None
    marker_issue = find_patchouli_marker_issue(en, zh)
    if marker_issue:
        log_warning(
            f"[ModDB] 手冊譯文的格式標記與 en_us 不同（{marker_issue}），仍匯入譯文：{member}"
        )
    return zh


def _read_blocks(
    zf: zipfile.ZipFile, budget: ZipReadBudget, member: str | None
) -> list[str] | None:
    """指南文字檔依段落切成的區塊文字（與 Markdown 翻譯流程同一套切法）；讀不出來回傳 None。"""
    if member is None:
        return None
    try:
        text = read_limited(zf, member, budget=budget).decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return [block.text for block in extract_guide_blocks(text, member)]


def _aligned_blocks(
    en: list[str] | None, other: list[str] | None, member: str | None
) -> list[str] | None:
    """譯文區塊數和原文相同才逐段對應；不同代表指南改版後譯文沒跟上，不匯入以免錯位。"""
    if other is None or en is None:
        return other
    if len(en) == 1 and len(other) > 1:
        # 原文整頁只有一個區塊（沒有空行分段）、譯文有分段：整頁對整頁
        return ["\n\n".join(other)]
    if len(other) != len(en):
        log_info(
            f"[ModDB] 指南譯文的段落數與原文不同（{len(en)} / {len(other)}），不匯入譯文：{member}"
        )
        return None
    return other


class _MetaBlocks:
    """``_meta.json`` 的區塊：原文決定順序，譯文依鍵對上原文的區塊（缺的鍵為空字串）。"""

    def __init__(self, zf: zipfile.ZipFile, budget: ZipReadBudget) -> None:
        self._zf, self._budget = zf, budget
        self._paths: list[str] | None = None

    def _entries(self, member: str | None) -> list[tuple[str, str]] | None:
        if member is None:
            return None
        try:
            text = read_limited(self._zf, member, budget=self._budget).decode(
                "utf-8-sig"
            )
        except UnicodeDecodeError:
            return None
        return extract_meta_entries(text)

    def source(self, member: str | None) -> list[str] | None:
        entries = self._entries(member)
        if entries is None:
            return None
        self._paths = [path for path, _text in entries]
        return [text for _path, text in entries]

    def translation(
        self, _zf: zipfile.ZipFile, _budget: ZipReadBudget, member: str | None
    ) -> list[str] | None:
        entries = self._entries(member)
        if entries is None:
            return None
        if self._paths is None:
            # 沒有原文：選單序號是原文的順序，譯文自己的順序（缺鍵、換順序）會對到錯的條目，不匯入
            return None
        found = dict(entries)
        return [found.get(path, "") for path in self._paths]


def _guide_items(
    zf: zipfile.ZipFile,
    budget: ZipReadBudget,
    ident_key: tuple[str, str, str],
    members: dict[str, str],
    options: ScanOptions,
) -> list[ScanItem]:
    """指南（.md／.txt）：每個可翻譯段落一個條目，鍵值是 ``檔案鍵#段落序號``。"""
    kind, mod_id, file_key = ident_key
    read, align = _read_blocks, _aligned_blocks
    if file_key.endswith("/_meta.json"):
        # Oracle Index 選單：譯文依鍵對應原文（譯文可以缺鍵或換順序），不靠段落數
        meta = _MetaBlocks(zf, budget)
        en = meta.source(members.get("en_us"))
        read, align = meta.translation, lambda _en, other, _member: other
    else:
        en = read(zf, budget, members.get("en_us"))
    if en is None and not options.translated:
        return []  # 掃描 jar 以原文為準；沒有原文就沒有可匯入的條目
    tw = cn = None
    # 翻譯 ZIP 固定讀 zh_tw；zh_cn 只在使用者開啟「讀取自帶 zh_cn」時讀取。
    if options.read_jar_translations or options.translated:
        tw = align(en, read(zf, budget, members.get("zh_tw")), members.get("zh_tw"))
    if options.read_jar_translations:
        cn = align(en, read(zf, budget, members.get("zh_cn")), members.get("zh_cn"))
    if en is None and tw is not None and cn is not None and len(tw) != len(cn):
        # 沒有原文可對齊，繁中與簡中段落數不同就無法逐段對應：只匯入繁中
        log_info(
            f"[ModDB] 指南繁中與簡中的段落數不同（{len(tw)} / {len(cn)}），不匯入簡中：{members.get('zh_cn')}"
        )
        cn = None
    count = len(en) if en is not None else max(len(tw or []), len(cn or []))
    ident = FileIdentity(kind, mod_id, file_key, "en_us")
    out: list[ScanItem] = []
    for index in range(count):
        source_text = en[index] if en is not None else ""
        if source_text and contains_cjk(source_text):
            continue  # 原文已是中文，不是要翻譯的內容
        if source_text and not has_translatable_text(source_text):
            continue  # 只有元件標籤，沒有敘述文字
        zh_tw = zh_cn = ""
        source = options.translation_source if options.translated else None
        if tw is not None:
            raw = tw[index]
            if options.translated:
                zh_tw = raw
            elif contains_cjk(raw):
                zh_tw = apply_replace_rules(raw, options.rules)
        if cn is not None and contains_cjk(cn[index]):
            zh_cn = cn[index]
        out.append(
            ScanItem(
                kind=kind,
                mod_id=mod_id,
                key=ident.item_key(str(index)),
                en_us=source_text,
                zh_tw=zh_tw,
                zh_cn=zh_cn,
                source=source,
            )
        )
    return out


def _advancement_items(
    zf: zipfile.ZipFile,
    budget: ZipReadBudget,
    ident_key: tuple[str, str, str],
    members: dict[str, str],
) -> list[ScanItem]:
    """進度：``display.title``／``display.description`` 的字面文字（進度檔沒有語系變體）。"""
    kind, mod_id, file_key = ident_key
    data = _read_json_member(zf, budget, members.get("en_us"))
    ident = FileIdentity(kind, mod_id, file_key, "en_us")
    return [
        ScanItem(
            kind=kind,
            mod_id=mod_id,
            key=ident.item_key(path),
            en_us=text,
            zh_tw="",
            zh_cn="",
            source=None,
        )
        for path, text in advancement_texts(data).items()
    ]


def _patchouli_value_map(
    document: dict,
    member: str,
    context: PatchouliContext,
    *,
    include_localized: bool = False,
) -> tuple[dict[str, str], dict[str, PatchouliSemantic]]:
    semantics = iter_patchouli_semantics(
        document, PurePosixPath(member), context=context
    )
    values = {
        item.path: item.value
        for item in semantics
        if item.writer_allowed
        or (
            include_localized
            and item.kind == "display_nontranslatable"
            and item.reason == "empty_or_already_localized"
        )
    }
    return values, {item.path: item for item in semantics}


def _english_value_map(
    kind: str,
    document: dict | None,
    member: str | None,
    options: ScanOptions,
    context: PatchouliContext | None,
) -> tuple[dict[str, str], dict[str, PatchouliSemantic]]:
    if document is None or member is None:
        return {}, {}
    if kind == "patchouli":
        if context is None:
            return {}, {}
        return _patchouli_value_map(document, member, context)
    if options.clean_english:
        return (
            {
                item["path"]: item["source_text"]
                for item in extract_translatables(document, PurePosixPath(member))
            },
            {},
        )
    return extract_all_strings(document, is_lang=kind == "lang"), {}


def _translated_value_map(
    kind: str,
    document: dict | None,
    member: str | None,
    context: PatchouliContext | None,
) -> dict[str, str]:
    if document is None or member is None:
        return {}
    if kind == "patchouli":
        if context is None:
            return {}
        values, _ = _patchouli_value_map(
            document, member, context, include_localized=True
        )
        return values
    return extract_all_strings(document, is_lang=kind == "lang")


def _build_scan_items(
    *,
    ident: FileIdentity,
    paths: Sequence[str],
    kind: str,
    options: ScanOptions,
    en_items: Mapping[str, str],
    en_raw: Mapping[str, str],
    semantic_by_path: Mapping[str, PatchouliSemantic],
    tw_all: Mapping[str, str],
    tw_obj: dict | None,
    cn_obj: dict | None,
    exact_lang_paths: frozenset[str] = frozenset(),
) -> list[ScanItem]:
    out: list[ScanItem] = []
    for path in paths:
        key = ident.item_key(path)
        # 短字串回補的鍵只認中文文件的頂層同鍵，不讓點號鍵被解析成巢狀路徑
        lookup = _top_level_value if path in exact_lang_paths else get_by_path
        tw = cn = ""
        source = None
        if options.translated:
            tw = tw_all.get(path, "")
            source = options.translation_source
        elif tw_obj is not None:
            raw = lookup(tw_obj, path)
            if isinstance(raw, str) and contains_cjk(raw):
                tw = apply_replace_rules(raw, options.rules)
        if cn_obj is not None:
            raw_cn = lookup(cn_obj, path)
            if isinstance(raw_cn, str) and contains_cjk(raw_cn):
                cn = raw_cn
        if (
            entry_cleanup_category(
                kind,
                key,
                en_items.get(path) or en_raw.get(path, ""),
                tw or cn,
                semantic=semantic_by_path.get(path),
            )
            is not None
        ):
            continue
        source_text = en_items.get(path, "")
        if not source_text:
            raw_source = en_raw.get(path, "")
            if kind == "patchouli":
                semantic = semantic_by_path.get(path)
                if semantic is not None and semantic.ai_allowed:
                    source_text = raw_source
                elif raw_source:
                    continue
            elif raw_english_fallback_allowed(kind, path, raw_source):
                source_text = raw_source
            elif raw_source:
                continue
        out.append(
            ScanItem(
                kind=kind,
                mod_id=ident.mod_id,
                key=key,
                en_us=source_text,
                zh_tw=tw,
                zh_cn=cn,
                source=source,
            )
        )
    return out


def _top_level_value(document: Any, key: str) -> Any:
    """語言檔頂層精確鍵的值；文件不是物件或沒有這個鍵時回傳 None。"""
    return document.get(key) if isinstance(document, dict) else None


def _with_book_literals(
    zf: zipfile.ZipFile,
    budget: ZipReadBudget,
    en_member: str,
    en: dict,
) -> dict:
    """模組主語系檔補上 Modonomicon 書籍內的字面英文（鍵與原文相同）；既有的鍵不覆蓋。"""
    mod_id = main_lang_mod_id(en_member)
    if mod_id is None:
        return en

    def read_book(name: str) -> dict | None:
        try:
            return _read_json_member(zf, budget, name)
        except ArchiveBudgetError:
            raise  # 整包累計超限：不能只補部分書籍，交給外層中止這個 JAR
        except ZipSizeError:
            return None  # 單一書籍過大：只略過那一本

    extra = collect_mod_literals(zf.namelist(), read_book, mod_id, en)
    return {**en, **extra} if extra else en


def _items_for_group(
    zf: zipfile.ZipFile,
    budget: ZipReadBudget,
    ident_key: tuple[str, str, str],
    members: dict[str, str],
    options: ScanOptions,
    patchouli_contexts: Mapping[str, PatchouliContext] | None = None,
    dir_names: Sequence[str] = (),
    lang_found: _LangDiagnostics | None = None,
) -> list[ScanItem]:
    kind, mod_id, file_key = ident_key
    if kind == KIND_GUIDE:
        return _guide_items(zf, budget, ident_key, members, options)
    if kind == KIND_ADVANCEMENT:
        return _advancement_items(zf, budget, ident_key, members)
    en_member = members.get("en_us")
    # 短字串回補只看 jar 原始語言檔的鍵，不含之後補進的書籍字面文字；舊版 .lang 另外保留
    # 值的前後空白（`` to``、``and ``），與 JSON 語言檔一樣交給補回判斷
    found = lang_found if kind == "lang" else None
    unparsed = found.unparsed if found is not None else None
    en, original_en = _read_member_with_padding(zf, budget, en_member, unparsed)
    if kind == "lang" and en_member and isinstance(en, dict):
        en = _with_book_literals(zf, budget, en_member, en)
    if not options.translated and en is None:
        if found is not None and options.read_jar_translations:
            _check_unused_translations(zf, members, found)
        return []  # 掃描 jar 以原文為準；沒有 en_us 就沒有可匯入的條目

    patchouli_context = _patchouli_context_for_member(
        en_member or members.get("zh_tw") or members.get("zh_cn"),
        patchouli_contexts,
        dir_names,
    )
    if kind == "patchouli" and patchouli_context is None:
        patchouli_context = context_from_metadata(
            en_member or members.get("zh_tw") or members.get("zh_cn") or file_key,
            resolution_error="archive_context_missing",
        )

    # 英文與 Patchouli 語意判斷共用同一個 value map；關閉清理只放寬
    # 文字形狀篩選，不能繞過結構性保護。
    en_items, semantic_by_path = _english_value_map(
        kind, en, en_member, options, patchouli_context
    )

    tw_obj = cn_obj = tw_padded = cn_padded = None
    if options.read_jar_translations or options.translated:
        tw_obj, tw_padded = _read_member_with_padding(
            zf, budget, members.get("zh_tw"), unparsed
        )
    if options.read_jar_translations:
        cn_obj, cn_padded = _read_member_with_padding(
            zf, budget, members.get("zh_cn"), unparsed
        )
    if kind == "patchouli" and en is not None:
        # 手冊譯文以 JSON 路徑和原文對應；格式和 en_us 不同（頁數、欄位、舊版物品 NBT）
        # 時路徑會對到別頁，匯入只會把錯位的譯文寫進資料庫，所以不採用。
        tw_obj = _drop_stale_book(tw_obj, en, members.get("zh_tw"))
        cn_obj = _drop_stale_book(cn_obj, en, members.get("zh_cn"))

    paths = list(en_items)
    tw_all: dict[str, str] = {}
    if options.translated and tw_obj is not None:
        # 已翻譯來源：zh_tw 的每個字串都匯入，連 en_us 沒有的鍵值也收（原文先留空）
        tw_all = _translated_value_map(
            kind, tw_obj, members.get("zh_tw"), patchouli_context
        )
        paths += [p for p in tw_all if p not in en_items]
    if options.translated and tw_obj is None and cn_obj is not None:
        # 翻譯來源只有簡中：條目照樣建立（沒有 en_us 的鍵值也收），簡中交給匯入轉繁
        cn_all = _translated_value_map(
            kind, cn_obj, members.get("zh_cn"), patchouli_context
        )
        paths += [p for p in cn_all if p not in en_items]
    rescued: dict[str, str] = {}
    if kind == "lang" and not options.translated and options.clean_english:
        rescued = rescued_lang_values(
            mod_id=mod_id,
            english=original_en,
            extracted=en_items,
            translations=(tw_obj, cn_obj),
        )
        paths += list(rescued)
        # 補回的鍵採用保留前後空白的 jar 譯文（`` 與 ``），與保留空白的原文一致
        tw_obj = _with_padded_values(tw_obj, tw_padded, rescued)
        cn_obj = _with_padded_values(cn_obj, cn_padded, rescued)
    if not paths:
        return []

    ident = FileIdentity(kind, mod_id, file_key, "en_us")
    en_raw = (
        {path: item.value for path, item in semantic_by_path.items()}
        if options.translated and en is not None and kind == "patchouli"
        else (
            extract_all_strings(en, is_lang=kind == "lang")
            if options.translated and en is not None
            else rescued
        )
    )
    return _build_scan_items(
        ident=ident,
        paths=paths,
        kind=kind,
        options=options,
        en_items=en_items,
        en_raw=en_raw,
        semantic_by_path=semantic_by_path,
        tw_all=tw_all,
        tw_obj=tw_obj,
        cn_obj=cn_obj,
        exact_lang_paths=frozenset(rescued),
    )


def _reason(exc: BaseException) -> str:
    """略過原因：損毀的 jar 的例外訊息常是空字串或英文，補上可讀的說明。"""
    if isinstance(exc, zipfile.BadZipFile):
        return f"不是有效的 zip／jar（{exc}）"
    return str(exc) or exc.__class__.__name__


def _record_unparsed_lang(
    result: JarResult, label: str, current_label: str, members: Sequence[str]
) -> None:
    """語系檔存在但不是有效 JSON：同一個 jar 的其他內容照常匯入，這些檔案逐一記錄。"""
    for member in members:
        shown = member if current_label == label else f"{current_label}!{member}"
        result.unparsed_lang.append(shown)
        result.notes.append(f"語系檔無法解析，沒有讀到任何鍵：{shown}")
        result.issues.append(
            {
                "source_archive": label,
                "source_member": shown,
                "kind": "lang",
                "status": "parse_failed",
                "reason": "invalid_lang_json",
                "detail": "語系檔不是有效的 JSON 物件，未匯入其中的鍵",
            }
        )


def _record_unchecked_lang(
    result: JarResult,
    label: str,
    current_label: str,
    unchecked: Sequence[tuple[str, str]],
) -> None:
    """沒有英文、只做檢查的語系檔讀不到：內容是否有效未知，與「無法解析」分開記錄。"""
    for member, reason in unchecked:
        shown = member if current_label == label else f"{current_label}!{member}"
        result.unchecked_lang.append(shown)
        result.issues.append(
            {
                "source_archive": label,
                "source_member": shown,
                "kind": "lang",
                "status": "excluded",
                "reason": "unused_lang_not_checked",
                "detail": f"沒有對應的英文，譯文不會匯入；未能檢查內容：{reason}",
            }
        )


def _scan_archive(
    zf: zipfile.ZipFile,
    label: str,
    options: ScanOptions,
    dir_names: Sequence[str],
    result: JarResult,
    depth: int,
    tree: ZipReadBudget,
    should_cancel: Callable[[], bool] | None,
) -> None:
    """讀取一個 archive（含內嵌 jar）。安全上限（單一成員、archive、整棵樹）超過時設定 ``result.error``。"""

    items_before: dict[str, int] = {}  # 各內嵌 jar 開始讀取前已有的項目數
    check_tree = ZipReadBudget(label=label)
    check_tree.max_bytes = _UNUSED_CHECK_BYTES

    def visit_archive(
        current: zipfile.ZipFile,
        current_label: str,
        current_depth: int,
        _archive_chain: tuple[str, ...],
        current_budget: _DualBudget,
    ) -> bool:
        if current_depth:
            result.nested_jars += 1
        items_before[current_label] = len(result.items)
        names = current.namelist()
        groups = _group_members(names, options, dir_names)
        patchouli_contexts: dict[str, PatchouliContext] = {}
        if options.include_patchouli:
            claimed = {n for members in groups.values() for n in members.values()}
            sniff_diagnostics: list[str] = []
            sniff_result = sniffed_groups_detailed(
                current,
                names,
                claimed,
                translated=options.translated,
                diagnostics=sniff_diagnostics,
            )
            for key, members in sniff_result.groups.items():
                groups.setdefault(key, members)
            if sniff_result.budget_exhausted:
                result.sniff_incomplete = True
                result.notes.append(
                    "Book sniff 讀取預算耗盡，僅保留已確認的項目："
                    f"{sniff_result.budget_error}"
                )
                result.issues.append(
                    {
                        "source_archive": label,
                        "source_member": current_label,
                        "kind": "content_sniff",
                        "status": "pending",
                        "reason": "sniff_budget_exhausted",
                        "detail": sniff_result.budget_error,
                    }
                )
            for member in dict.fromkeys(sniff_diagnostics):
                result.invalid_books.append(f"{current_label}:{member}")
                result.notes.append(
                    f"略過無法解析的書籍 JSON：{current_label}:{member}"
                )
                result.issues.append(
                    {
                        "source_archive": label,
                        "source_member": (
                            member
                            if current_label == label
                            else f"{current_label}!{member}"
                        ),
                        "kind": "patchouli",
                        "status": "parse_failed",
                        "reason": "invalid_book_json",
                        "detail": "書籍格式候選無法解析，未建立虛假 entry",
                    }
                )
            patchouli_contexts = (
                _patchouli_contexts_for_archive(
                    current, current_budget, names, dir_names
                )
                if any(kind == "patchouli" for kind, _mod, _file in groups)
                else {}
            )
        lang_found = _LangDiagnostics(
            _DualBudget(ZipReadBudget(label=current_label), check_tree, should_cancel)
        )
        for ident_key, members in groups.items():
            try:
                result.items.extend(
                    _items_for_group(
                        current,
                        current_budget,
                        ident_key,
                        members,
                        options,
                        patchouli_contexts,
                        dir_names,
                        lang_found,
                    )
                )
            except ZipSizeError as exc:
                result.error = str(exc)
                return False
        _record_unparsed_lang(result, label, current_label, lang_found.unparsed)
        _record_unchecked_lang(result, label, current_label, lang_found.unchecked)
        return not result.error

    def make_child_budget(child_label: str) -> _DualBudget:
        return _DualBudget(_new_budget(options, child_label), tree, should_cancel)

    def on_nested_error(child_label: str, name: str, exc: BaseException) -> None:
        result.skipped_nested += 1
        if child_label in items_before:
            # 讀到一半才失敗：已取出的項目一併捨棄，才不會匯入標示為略過的內容
            del result.items[items_before[child_label] :]
        result.notes.append(f"略過內嵌 jar {child_label}：{_reason(exc)}")
        result.issues.append(
            {
                "source_archive": label,
                "source_member": child_label,
                "kind": "nested_archive",
                "status": "excluded",
                "reason": "nested_archive_read_failed",
                "detail": _reason(exc),
            }
        )

    def on_loader_error(member_label: str, name: str, exc: BaseException) -> None:
        result.loader_unchecked.append(member_label)
        result.notes.append(
            f"無法檢查內嵌模組的載入宣告 {member_label}：{_reason(exc)}"
        )
        result.issues.append(
            {
                "source_archive": label,
                "source_member": member_label,
                "kind": "nested_archive",
                "status": "pending",
                "reason": "nested_loader_unreadable",
                "detail": f"可能有內嵌模組沒被找到：{_reason(exc)}",
            }
        )

    def on_nested_truncated(child_label: str, depth: int) -> None:
        result.truncated_nested += 1
        result.notes.append(f"內嵌 jar 深度超過上限（depth={depth}）：{child_label}")
        result.issues.append(
            {
                "source_archive": label,
                "source_member": child_label,
                "kind": "nested_archive",
                "status": "excluded",
                "reason": "nested_archive_depth_limit",
                "detail": f"depth={depth}",
            }
        )

    root_budget = _DualBudget(_new_budget(options, label), tree, should_cancel)
    try:
        walk_nested_archives(
            zf,
            label,
            root_budget,
            visit_archive,
            budget_factory=make_child_budget,
            should_cancel=should_cancel,
            max_depth=MAX_NESTED_DEPTH,
            on_nested_error=on_nested_error,
            on_nested_truncated=on_nested_truncated,
            on_loader_error=on_loader_error,
            archive_max_bytes=MAX_FILE_BYTES,
            scan_nested=options.scan_nested,
            nested_name_predicate=(
                (lambda name: name.lower().endswith(".jar"))
                if options.translated
                else None
            ),
        )
    except ArchiveBudgetError as exc:
        result.error = str(exc)


def scan_jar(
    path: str | Path,
    options: ScanOptions,
    dir_names: Sequence[str] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> JarResult:
    """讀取單一 jar／zip（含內嵌 jar）的語言與書籍項目。同一個鍵值只保留第一筆。

    失敗契約：``result.error`` 有值（無法讀取、超過安全上限）時 ``items`` 一律清空，
    呼叫端不得寫入部分資料。取消（``result.cancelled``）同理。
    """
    p = Path(path)
    result = JarResult(name=p.name)
    dirs = tuple(dir_names) if dir_names is not None else patchouli_dir_names()
    try:
        with zipfile.ZipFile(p) as zf:
            _scan_archive(
                zf,
                p.name,
                options,
                dirs,
                result,
                0,
                _new_tree_budget(options, p.name),
                should_cancel,
            )
    except ScanCancelled:
        result.cancelled, result.items = True, []
        return result
    except (zipfile.BadZipFile, OSError, zlib.error) as exc:
        result.error = f"無法讀取：{exc}"
        result.items = []
        return result
    if result.error:
        result.items = []
        return result
    seen: set[tuple[str, str, str]] = set()
    unique: list[ScanItem] = []
    for item in result.items:
        marker = (item.kind, item.mod_id, item.key)
        if marker not in seen:
            seen.add(marker)
            unique.append(item)
    result.items = unique
    return result


def find_jars(folder: str | Path, *, translated: bool = False) -> list[Path]:
    """要掃描的檔案（排序，順序固定）。

    傳入單一檔案就只掃它；資料夾則遞迴找 jar（``translated`` 時也找 zip）。
    """
    path = Path(folder)
    if path.is_file():
        return [path]
    patterns = ("*.jar", "*.zip") if translated else ("*.jar",)
    found = {p for pattern in patterns for p in path.rglob(pattern)}
    return sorted(found, key=lambda x: x.as_posix().lower())


def _source_archive_identity(root: str | Path, archive: str | Path) -> str:
    """Return a stable source identity relative to the scan root.

    ``JarResult.name`` intentionally stays short for progress messages, but
    persisted content issues need to distinguish same-named jars in different
    subdirectories.  A relative POSIX path is stable across platforms and is
    sufficient to identify the outer archive within one scan context.
    """
    root_path = Path(root)
    archive_path = Path(archive)
    try:
        return archive_path.resolve().relative_to(root_path.resolve()).as_posix()
    except (OSError, ValueError):
        return archive_path.name


def _progress(
    done: int, jars: Sequence[Path], result: JarResult, log: str, level: str = "info"
) -> dict[str, Any]:
    """一個 jar 處理完的進度更新；略過內嵌 jar 時附上說明並升為警告。"""
    if _is_partial_result(result) and not result.error:
        details = []
        if result.skipped_nested:
            details.append(f"略過 {result.skipped_nested} 個損毀或過大的內嵌 jar")
        if result.truncated_nested:
            details.append(f"截斷 {result.truncated_nested} 個超過深度上限的內嵌 jar")
        if result.sniff_incomplete:
            details.append("Book sniff 讀取預算耗盡，僅保留已確認的項目")
        if result.loader_unchecked:
            details.append(
                f"{len(result.loader_unchecked)} 個載入宣告讀不到，可能有內嵌模組沒被找到"
            )
        if result.unparsed_lang:
            details.append(f"{len(result.unparsed_lang)} 個語系檔無法解析")
        if result.unchecked_lang:
            details.append(
                f"{len(result.unchecked_lang)} 個沒有對應英文的語系檔未能檢查內容"
            )
        log += "（" + "；".join(details) + "）"
        level = "warning"
        log += "".join(f"\n　⚠️ {note}" for note in result.notes)
    return {"progress": done / len(jars), "log": log, "level": level}


def _is_partial_result(result: JarResult) -> bool:
    """是否有任何來源內容未能完整驗證。"""
    return bool(
        result.skipped_nested
        or result.truncated_nested
        or result.sniff_incomplete
        or result.unparsed_lang
        or result.unchecked_lang
        or result.loader_unchecked
    )


def ingest_counts_text(stats: IngestStats, *, always_changed: bool = False) -> str:
    """「新增 N　補入 N　略過 N　補上原文 N　原文已變動 N」：預覽與實際掃描共用同一組欄位與用語。"""
    return (
        f"新增 {stats.new_entries:,}"
        f"　補入 {stats.added_translations:,}　略過 {stats.existing:,}"
        + (f"　補上原文 {stats.adopted:,}" if stats.adopted else "")
        + (
            f"　原文已變動 {stats.en_changed:,}"
            if stats.en_changed or always_changed
            else ""
        )
    )


def _ingest_log(result: JarResult, stats: IngestStats) -> str:
    return f"{result.name}　{ingest_counts_text(stats)}"


class _IngestBuffer:
    """累積讀好的 jar，滿一批才以單一交易寫入資料庫（每次提交的固定成本不隨 jar 數成長）。"""

    MAX_JARS = 32
    MAX_ITEMS = 15_000

    def __init__(
        self, db, version: str, convert, touched: set[int] | None = None
    ) -> None:
        self.db, self.version, self.convert = db, version, convert
        self.touched = touched
        self.pending: list[tuple[int, JarResult]] = []
        self.items = 0

    def add(self, done: int, result: JarResult) -> bool:
        """加入一個 jar；回傳是否該寫入了。"""
        self.pending.append((done, result))
        self.items += len(result.items)
        return len(self.pending) >= self.MAX_JARS or self.items >= self.MAX_ITEMS

    def flush(self) -> list[tuple[int, JarResult, IngestStats]]:
        pending, self.pending, self.items = self.pending, [], 0
        if not pending:
            return []
        try:
            stats = self.db.ingest_many(
                self.version,
                [r.items for _, r in pending],
                self.convert,
                entry_ids_out=self.touched,
            )
        except sqlite3.Error as exc:
            names = "、".join(r.name for _, r in pending[:3])
            raise RuntimeError(
                f"寫入資料庫失敗（{names}{'…' if len(pending) > 3 else ''}，"
                f"版本 {self.version}，資料庫 {self.db.path}）：{exc}"
            ) from exc
        return [(d, r, st) for (d, r), st in zip(pending, stats, strict=True)]


def _flush(
    buffer: _IngestBuffer, report: ScanReport, jars: Sequence[Path]
) -> Generator[dict[str, Any], None, None]:
    for done, result, stats in buffer.flush():
        report.stats.add(stats)
        yield _progress(done, jars, result, _ingest_log(result, stats))


def _ingest_pack_result(
    db: TranslationDB | None,
    preview: PreviewIngestTarget | None,
    result: PackScanResult,
    version: str,
    convert: Callable[[str], str] | None,
    touched: set[int] | None = None,
) -> IngestStats:
    """以與 jar 相同的分類規則匯入模組包文字。"""
    if preview is not None:
        # 預覽不能改動來源引用索引；條目分類仍與正式匯入相同。
        if not result.items:
            return IngestStats()
        return preview_ingest_many(preview, [result.items], convert)[0]
    if db is None:
        raise ValueError("模組包來源需要資料庫才能寫入")
    ingest_started = time.perf_counter()
    _LOG.info(
        "[模組包來源] 開始寫入資料庫：項目 %d，跨格式引用 %d",
        len(result.items),
        len(result.references),
    )
    stats = db.ingest_many(
        version,
        [result.items],
        convert,
        stale_origins=result.stale_origins,
        entry_ids_out=touched,
    )[0]
    _LOG.info(
        "[模組包來源] 資料庫寫入完成：耗時 %.3f 秒，新增 %d，補入譯文 %d，"
        "略過 %d，原文已變動 %d",
        time.perf_counter() - ingest_started,
        stats.new_entries,
        stats.added_translations,
        stats.existing,
        stats.en_changed,
    )
    references_started = time.perf_counter()
    # 譯文補進既有模組包時，引用索引是原模組包的完整快照，不能被這次的內容取代
    if not result.adopted_existing:
        db.record_source_references(
            version,
            result.references,
            pack_scope=result.pack_scope,
        )
    _LOG.info(
        "[模組包來源] 跨格式引用寫入完成：耗時 %.3f 秒，引用 %d",
        time.perf_counter() - references_started,
        len(result.references),
    )
    return stats


_PACK_SOURCE_LABELS = {
    "kubejs": "KubeJS",
    "ftb_quests": "FTB Quests",
}
_PACK_ISSUE_LOG_LIMIT = 20


def _pack_issue_log(issue: Mapping[str, object]) -> str:
    source = str(
        issue.get("source_archive") or issue.get("source_member") or "未知來源"
    )
    reason = str(issue.get("reason") or "unknown")
    detail = str(issue.get("detail") or "")
    suffix = f"：{detail}" if detail else ""
    return f"⚠️ 模組包來源問題：{source} [{reason}]{suffix}"


def _pack_source_updates(
    result: PackScanResult,
    ingest_stats: IngestStats,
    *,
    dry_run: bool,
) -> Generator[dict[str, Any], None, None]:
    """把模組包掃描結果轉成既有 UI／後台共用的階段日誌。"""
    breakdown = result.source_breakdown()
    for source, label in _PACK_SOURCE_LABELS.items():
        if not result.source_directories.get(source):
            continue
        stats = breakdown[source]
        yield {
            "progress": 0.0,
            "log": (
                f"📖 {label}：掃描 {stats['files_seen']:,} 個檔案，"
                f"讀取成功 {stats['files_read']:,} 個，"
                f"可用來源 {stats['sources_found']:,} 個，"
                f"找到 {stats['items_found']:,} 個文字候選，"
                f"建立 {stats['references_found']:,} 個跨格式引用"
            ),
            "level": "info",
        }

    if result.locale_fallbacks:
        locales = "、".join(
            f"{namespace}→{locale}"
            for namespace, locale in sorted(result.locale_fallbacks.items())
        )
        yield {
            "progress": 0.0,
            "log": f"🌐 模組包語系：沒有 en_us，使用最多內容語系（{locales}）",
            "level": "info",
        }

    for issue in result.issues[:_PACK_ISSUE_LOG_LIMIT]:
        yield {"progress": 0.0, "log": _pack_issue_log(issue), "level": "warning"}
    if len(result.issues) > _PACK_ISSUE_LOG_LIMIT:
        yield {
            "progress": 0.0,
            "log": (
                f"⚠️ 模組包來源另有 {len(result.issues) - _PACK_ISSUE_LOG_LIMIT:,} "
                "筆問題，完整內容保留在掃描報告與資料庫"
            ),
            "level": "warning",
        }

    yield {
        "progress": 0.0,
        "log": (
            f"📦 模組包來源分析完成：讀取 {result.files_seen:,} 個檔案，"
            f"找到 {len(result.items):,} 個文字候選，"
            f"建立 {len(result.references):,} 個跨格式引用，"
            f"問題 {len(result.issues):,} 筆"
        ),
        "level": "warning" if result.issues else "info",
    }
    phase = "預覽匯入統計（未寫入）" if dry_run else "匯入資料庫"
    yield {
        "progress": 0.0,
        "log": f"📥 模組包來源{phase}：{ingest_counts_text(ingest_stats, always_changed=True)}",
        "level": "info",
    }


def _pack_source_from_zip(folder: Path, options: ScanOptions) -> bool:
    """翻譯 ZIP 模式選的是單一 ZIP 檔：模組包來源要從 ZIP 內抽出才能掃。"""
    return options.translated and folder.is_file() and folder.suffix.lower() == ".zip"


def _scan_pack_content(
    db: TranslationDB | None,
    preview: Any,
    folder: str | Path,
    options: ScanOptions,
    convert: Callable[[str], str] | None,
    report: ScanReport,
    has_jars: bool,
    should_cancel: Callable[[], bool] | None = None,
) -> Generator[dict[str, Any], None, tuple[PackScanResult, IngestStats | None, bool]]:
    """分析並匯入 KubeJS／FTB Quests 模組包來源；回傳 ``(結果, 匯入統計, 找不到根目錄)``。

    選資料夾時直接掃該資料夾；選單一 ZIP 檔時先把 ``kubejs``、``config/ftbquests/quests``
    抽到暫存目錄再掃，模組包身分由 ZIP 決定（見 ``zip_pack_scope``），暫存目錄用完即刪。
    """
    empty = PackScanResult()
    path = Path(folder)
    from_zip = _pack_source_from_zip(path, options)
    if not options.include_pack_content or (
        options.translated and not path.is_dir() and not from_zip
    ):
        return empty, None, False
    with tempfile.TemporaryDirectory(prefix="moddb_pack_") as tmp:
        search: str | Path = folder
        extract_issues: list[dict[str, str]] = []
        if from_zip:
            search = Path(tmp).resolve()
            extract_issues = extract_pack_members(
                path, search, should_cancel=should_cancel
            )

        def shown(root: Path) -> str:
            """畫面與報告顯示：ZIP 來源用 ``ZIP路徑!/內部路徑``，不洩漏暫存目錄。"""
            if not from_zip:
                return str(root)
            inner = root.relative_to(search).as_posix()
            return str(folder) if inner == "." else f"{folder}!/{inner}"

        # 只看所選路徑本身與底下，不往上層找，避免匯入所選資料夾以外的內容
        pack_roots = discover_pack_roots(search, include_parents=False)
        if from_zip:
            pack_roots = [
                root for root in pack_roots if search in (root, *root.parents)
            ]
        report.pack_root_candidates = [shown(root) for root in pack_roots]
        if len(pack_roots) != 1:
            for issue in extract_issues:
                report.add_issue(issue)
            missing = yield from _report_pack_root_problem(
                folder, report, pack_roots, has_jars
            )
            return empty, None, missing
        pack_root = pack_roots[0]
        report.pack_root = shown(pack_root)
        yield {
            "progress": 0.0,
            "log": f"📦 模組包來源：開始分析 {report.pack_root}",
            "level": "info",
        }
        scope = zip_pack_scope(path) if from_zip else None
        pack_result = _scan_pack_for_options(pack_root, options, scope)
        if options.translated:
            pack_result = yield from _adopt_translated_pack(
                db, pack_root, options, pack_result
            )
        if from_zip:
            # 問題清單會寫進資料庫與報告：不留暫存目錄路徑，改成 ZIP!/內部路徑。
            for issue in pack_result.issues:
                for key, value in issue.items():
                    issue[key] = str(value).replace(str(search), f"{folder}!")
        pack_result.issues.extend(extract_issues)
        if should_cancel is not None and should_cancel():
            # 分析與配對可能耗時數秒；使用者在這段期間取消時，寫入前停止。
            report.cancelled = True
            yield {
                "progress": 1.0,
                "log": "⚠️ 模組包來源掃描已取消，未寫入資料庫",
                "level": "warning",
                "report": report,
            }
            return empty, None, False
        _record_pack_scan(report, pack_result)
        stats = _ingest_pack_result(
            db,
            preview,
            pack_result,
            options.version,
            convert,
            report.touched_entry_ids,
        )
        report.stats.add(stats)
        yield from _pack_source_updates(pack_result, stats, dry_run=options.dry_run)
        return pack_result, stats, False


def _scan_pack_for_options(
    pack_root: Path, options: ScanOptions, scope: str | None
) -> PackScanResult:
    """掃描模組包；翻譯來源關閉「讀取模組自帶 zh_cn」時，掃描器不讀 zh_cn 語系。"""
    return scan_pack_sources(
        pack_root,
        options.version,
        scope=scope,
        read_zh_cn=options.read_jar_translations or not options.translated,
    )


def _record_pack_scan(report: ScanReport, pack_result: PackScanResult) -> None:
    """把模組包掃描結果的統計與問題寫進掃描報告。"""
    report.pack_items_found = len(pack_result.items)
    report.pack_files_seen = pack_result.files_seen
    report.pack_sources = len(pack_result.sources_found)
    report.pack_references = len(pack_result.references)
    report.pack_locale_fallbacks = dict(pack_result.locale_fallbacks)
    report.pack_source_breakdown = pack_result.source_breakdown()
    for issue in pack_result.issues:
        report.add_issue(issue)


def _adopt_translated_pack(
    db: TranslationDB | None,
    pack_root: Path,
    options: ScanOptions,
    pack_result: PackScanResult,
) -> Generator[dict[str, Any], None, PackScanResult]:
    """翻譯來源的模組包內容：歸在所選譯文來源；只有譯文時對到既有模組包就只補譯文、保留原本英文。"""
    pack_result = yield from _match_existing_pack(db, pack_root, options, pack_result)
    # 與翻譯 ZIP 內的 lang 一致：譯文歸在使用者選的來源標記。
    pack_result.items = [
        replace(item, source=options.translation_source) for item in pack_result.items
    ]
    return pack_result


def _match_existing_pack(
    db: TranslationDB | None,
    pack_root: Path,
    options: ScanOptions,
    pack_result: PackScanResult,
) -> Generator[dict[str, Any], None, PackScanResult]:
    match = (
        match_existing_scope(db, options.version, pack_result.items)
        if db is not None
        else None
    )
    if match is None:
        if locale_only_items(pack_result.items):
            yield {
                "progress": 0.0,
                "log": (
                    "📦 模組包來源只有譯文，資料庫中找不到唯一對得上的既有模組包，"
                    "將以新的模組包身分新增"
                ),
                "level": "info",
            }
        return pack_result
    if pack_result.pack_scope in match.scopes and not carries_translation(
        pack_result.items, match
    ):
        # 對到這份輸入自己的身分，內容也不是譯文（同一個 ZIP 再匯入）：它就是原始來源，
        # 照一般匯入更新來源雜湊、引用與過期來源。
        return pack_result
    # 同一個身分但內容已是中文（原資料夾就地翻譯後再匯入）一樣只補譯文：照一般匯入
    # 會把中文當成新原文，全部記成原文已變動而補不進譯文。
    if pack_result.pack_scope in match.scopes:
        # 同一個模組包就地翻譯後重新匯入時，翻譯只屬於這個精確身分；
        # 不可因其他版本共用 key 而把內容同步到那些模組包。
        match = restrict_to_scope(match, pack_result.pack_scope)
    adopted = keep_existing_originals(pack_result.items, match)
    pack_result.adopted_existing = True
    # 譯文輸入不是原模組包的檔案：不清理原包的來源紀錄
    pack_result.stale_origins = []
    pack_result.items = adopted.items
    for reason, detail in _adoption_problems(adopted):
        pack_result.issues.append(
            {
                "source_archive": str(pack_root),
                "source_member": "",
                "kind": "pack_source",
                "status": "pending",
                "reason": reason,
                "detail": detail,
            }
        )
        yield {"progress": 0.0, "log": f"📦 {detail}", "level": "warning"}
    names = "、".join(match.scopes)
    yield {
        "progress": 0.0,
        "log": (
            f"📦 對到既有模組包 {names}：最多 {match.overlap}/{match.total} 筆 key 相符，"
            "相符的條目只補譯文、保留原本的英文"
        ),
        "level": "info",
    }
    return pack_result


def _adoption_problems(adopted: AdoptedItems) -> list[tuple[str, str]]:
    """譯文補進既有模組包時沒匯入的項目：``[(問題代碼, 說明)]``。"""
    cases = (
        (
            "translation_without_original",
            adopted.without_original,
            "筆譯文在對到的既有模組包中沒有對應的 key，沒有英文原文可對照，未匯入",
        ),
        (
            "translation_original_differs",
            adopted.original_differs,
            "筆譯文對應的原文對不上：各模組包原文不同或未知時只補進 key 相符最多的"
            + "模組包（沒有唯一最多者時未匯入）；輸入自帶的原文與既有原文不同時未匯入",
        ),
        (
            "translation_pack_ambiguous",
            adopted.no_single_pack,
            "筆帶英文的項目沒有唯一對得上的模組包，未匯入",
        ),
    )
    return [(reason, f"{len(items)} {text}") for reason, items, text in cases if items]


def _report_pack_root_problem(
    folder: str | Path,
    report: ScanReport,
    pack_roots: list[Path],
    has_jars: bool,
) -> Generator[dict[str, Any], None, bool]:
    """找不到或有多個模組包根目錄：回報原因，不自動合併；回傳是否為「找不到」。"""
    if not pack_roots:
        if has_jars:
            yield {
                "progress": 0.0,
                "log": (
                    "📦 模組包來源：未找到 kubejs 或 "
                    "config/ftbquests/quests，略過 KubeJS／FTB Quests 分析"
                ),
                "level": "info",
            }
        return True
    report.pack_root_ambiguous = True
    choices = "、".join(report.pack_root_candidates[:8])
    yield {
        "progress": 0.0,
        "log": f"📦 模組包來源有多個候選，未自動合併：{choices}；請明確選擇根目錄",
        "level": "warning",
    }
    report.add_issue(
        {
            "source_archive": str(folder),
            "source_member": "",
            "kind": "pack_source",
            "status": "pending",
            "reason": "pack_root_ambiguous",
            "detail": "multiple pack roots require explicit selection",
        }
    )
    return False


def scan_folder_generator(
    db: TranslationDB | None,
    folder: str | Path,
    options: ScanOptions,
    *,
    should_cancel: Callable[[], bool] | None = None,
    workers: int = 4,
) -> Generator[dict[str, Any], None, None]:
    """掃描資料夾並寫入資料庫；每個 jar 完成就 yield 一次進度（與其他服務相同的格式）。

    最後一次 yield 帶 ``report``（``ScanReport``）。
    """
    report = ScanReport(version=options.version, dry_run=options.dry_run)
    if db is None and not options.dry_run:
        raise ValueError("需要資料庫才能寫入掃描結果")
    jars = find_jars(folder, translated=options.translated)
    report.jars_total = len(jars)
    options = replace(options, rules=load_rules() if options.apply_rules else [])
    if options.include_pack_content and _pack_source_from_zip(Path(folder), options):
        # 單一 ZIP 的 KubeJS 語系由模組包掃描器抽出處理，一般 ZIP 掃描不再重複讀。
        options = replace(options, exclude_kubejs_pack_lang=True)
    convert = make_converter(options.rules) if options.convert_cn else None
    preview = (
        (
            db.scan_preview_target(options.version)
            if db is not None
            else PreviewIngestTarget(None, options.version)
        )
        if options.dry_run
        else None
    )
    pack_result, _pack_ingest_stats, pack_root_missing = yield from _scan_pack_content(
        db, preview, folder, options, convert, report, bool(jars), should_cancel
    )
    if report.cancelled:
        return
    has_pack_content = bool(
        pack_result.sources_found
        or pack_result.items
        or pack_result.references
        or pack_result.issues
    )
    if not jars and not has_pack_content:
        if db is not None and not options.dry_run:
            # An empty completed scan is a valid current snapshot.  Persisting
            # it clears issues from jars that were removed since the last scan.
            db.record_scan(
                options.version,
                str(folder),
                report.as_dict(),
                issues=[],
            )
        missing_pack_log = ""
        if pack_root_missing:
            missing_pack_log = "📦 模組包來源未找到 kubejs 或 config/ftbquests/quests；"
        elif report.pack_root_ambiguous:
            missing_pack_log = "📦 模組包來源有多個候選，尚未選定根目錄；"
        yield {
            "progress": 1.0,
            "log": (
                f"{missing_pack_log}⚠️ 在 {folder} 找不到任何 "
                f"{'jar／zip' if options.translated else 'jar'}"
                "（請確認路徑，以及資料夾內是否有檔案）"
            ),
            "level": "warning",
            "report": report,
        }
        return

    dirs = patchouli_dir_names()
    yield {
        "progress": 0.0,
        "log": (
            f"🔍 找到 {len(jars)} 個翻譯檔（ZIP／jar），版本 {options.version}"
            if options.translated
            else f"🔍 找到 {len(jars)} 個 jar，版本 {options.version}"
        ),
    }

    done = 0
    buffer = _IngestBuffer(db, options.version, convert, report.touched_entry_ids)

    with (
        scan_executor(
            options,
            dirs,
            workers=workers,
            jar_count=len(jars),
            should_cancel=should_cancel,
        ) as (pool, submit),
        bounded_as_completed(
            pool,
            jars,
            submit,
            max_in_flight=max(1, workers) * 2,
        ) as completed,
    ):
        for fut, _jar_path in completed:
            if should_cancel is not None and should_cancel():
                report.cancelled = True
                break
            result: JarResult = fut.result()
            source_archive = _source_archive_identity(folder, _jar_path)
            replay_logs(result.logs)
            if result.cancelled:
                report.cancelled = True
                break
            done += 1
            for issue in result.issues:
                report.add_issue({**issue, "source_archive": source_archive})
            report.nested_jars += result.nested_jars
            report.skipped_nested += result.skipped_nested
            report.truncated_nested += result.truncated_nested
            report.unparsed_lang += len(result.unparsed_lang)
            if _is_partial_result(result):
                report.partial_jars += 1
            if (
                result.error
            ):  # 失敗的 archive 不寫入任何資料（避免只匯入一部分卻顯示成功）
                report.jars_failed.append(result.name)
                report.add_issue(
                    {
                        "source_archive": source_archive,
                        "source_member": "",
                        "kind": "archive",
                        "status": "parse_failed",
                        "reason": "archive_read_failed",
                        "detail": result.error,
                    }
                )
                yield _progress(
                    done,
                    jars,
                    result,
                    f"❌ {result.name}　未寫入：{result.error}",
                    "error",
                )
            elif not result.has_lang:
                report.jars_without_lang += 1
                yield _progress(done, jars, result, f"{result.name}　沒有語言檔")
            else:
                report.jars_with_lang += 1
                report.items_found += len(result.items)
                if preview is not None:
                    stats = preview_ingest_many(preview, [result.items], convert)[0]
                    report.stats.add(stats)
                    yield _progress(
                        done, jars, result, f"🔎 {_ingest_log(result, stats)}（預覽）"
                    )
                elif buffer.add(done, result):
                    yield from _flush(buffer, report, jars)
        # 取消或結束時，已讀取的 jar 也要寫入
        yield from _flush(buffer, report, jars)

    unit = "個檔案" if options.translated else "個 jar"
    found = f"{report.jars_with_lang:,} {unit} 含語言檔，共 {report.items_found:,} 項"
    counts = ingest_counts_text(report.stats, always_changed=True)
    if preview is not None:
        state = "已取消（只統計已讀取的檔案）" if report.cancelled else "完成"
        summary = f"🔎 預覽{state}：{found}；{counts}（未寫入）"
    else:
        state = (
            "已取消（已處理的檔案已寫入，其餘未處理）" if report.cancelled else "完成"
        )
        db.record_scan(
            options.version,
            str(folder),
            report.as_dict(),
            issues=report.issues if not report.cancelled else None,
            replace_issues=not report.cancelled,
        )
        summary = f"🎉 掃描{state}：{found}；{counts}"
    if report.jars_failed:
        summary += (
            f"　⚠️ 失敗 {len(report.jars_failed)} 個（{'、'.join(report.jars_failed[:5])}"
            f"{'…' if len(report.jars_failed) > 5 else ''}）"
        )
    if report.partial_jars:
        summary += f"　⚠️ 部分掃描 {report.partial_jars} 個"
    yield {
        "progress": 1.0,
        "log": summary,
        "level": (
            "warning"
            if report.jars_failed or report.partial_jars or report.cancelled
            else "info"
        ),
        "report": report,
    }
