"""models.py

資料庫對外回傳的資料結構（上層 UI / 翻譯流程不直接碰 SQL 或資料表欄位）。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from translation_tool.translation_db.smart_review_status import (
    MANUAL_EDIT_STATUSES,
    SmartReviewStatus,
)
from translation_tool.translation_db.variants import VariantRow

# Keep the accepted values in the storage model so the DB matcher and every UI
# that exposes this filter cannot silently drift apart when a new format kind
# adds a diagnostic category.
# 非阻擋的格式提示（``FormatAdvisory.category``）；可篩選，但不算「特殊字元不一致」
QUALITY_ADVISORY_STATUSES: tuple[str, ...] = (
    "argument_count",
    "argument_order",
    "format_uncertain",
    "argument_conversion",
    "literal_percent",
)
QUALITY_TOKEN_CATEGORIES: tuple[str, ...] = (
    "all",
    "placeholder",
    "minecraft",
    "patchouli",
    "newline",
    "color",
    "markup",
    "guide",
    "other",
)


@dataclass(frozen=True)
class EntryRow:
    """條目清單的一列。"""

    id: int
    kind: str
    mc_version: str
    mod_id: str
    key: str
    en_us: str
    zh_tw: str  # 生效譯文；沒有則為空字串
    source: int | None  # 生效譯文的來源；沒有則 None
    checker: str
    diff: bool  # 其他版本相同內容的生效譯文與此不同
    review_status: str | None = None
    created_at: str | None = None
    translation_created_at: str | None = None
    effective_updated_at: str | None = None
    last_manual_at: str | None = None
    quality_state: str = "unknown_source"
    quality_issues: tuple[str, ...] = ()
    whitespace_note: str = ""
    # 外語來源條目的推定英文原文與來源狀態（見 ``check_source``）；None 表示只以 ``en_us`` 比對
    check_source: str | None = None
    source_status: str = "assumed"

    @property
    def can_confirm(self) -> bool:
        """還能不能按審核：未審核，或只是「同文統一」抄來、還沒逐筆確認過的。"""
        from translation_tool.translation_db.schema import SAME_TEXT_CHECKER

        return (
            self.review_status not in ("reviewed", "legacy_unknown")
            or self.checker == SAME_TEXT_CHECKER
        )

    @property
    def state(self) -> str:
        """none / diff / manual / ok（與條目清單的色點對應）。"""
        if not self.zh_tw:
            return "none"
        if self.diff:
            return "diff"
        from translation_tool.translation_db.schema import SRC_MANUAL

        return "manual" if self.source == SRC_MANUAL else "ok"


@dataclass(frozen=True)
class SameSourceAIEntry:
    """目前生效來源為 AI，且譯文與非空原文完全相同的條目。"""

    entry_id: int
    kind: str
    mod_id: str
    key: str
    en_us: str
    current_ai_translation: str
    mc_version: str
    source_id: int | None = None
    revision: int | None = None
    checker: str = ""
    review_status: str | None = None
    # 原文的可信來源語系；查詢後由服務層補上，無法確定為 None
    source_locale: str | None = None


@dataclass(frozen=True)
class AITranslationReplaceResult:
    """專用 AI 譯文 compare-and-set 的結果。"""

    status: str  # updated / unchanged / skipped_changed
    synced_other_versions: int = 0  # 同步更新的其他版本來源列數
    shadowed: bool = False  # 已寫入，但來源優先序讓別的譯文仍然生效


@dataclass(frozen=True)
class TranslationRow:
    source: int
    zh_tw: str
    zh_cn: str
    checker: str
    updated_at: str
    review_status: str | None = None
    created_at: str | None = None
    revision: int | None = None


@dataclass(frozen=True)
class SameKeyRow:
    """同一個 (類型, 模組, 鍵值) 在其他版本的資料。"""

    entry_id: int
    mc_version: str
    en_us: str
    same_text: bool  # 原文與目前條目相同（手動儲存時會被一併取代）
    zh_tw: str
    source: int | None
    review_status: str | None = None


@dataclass(frozen=True)
class SameTextRow:
    """原文相同、但鍵值或模組不同的條目。"""

    entry_id: int
    mc_version: str
    mod_id: str
    key: str
    zh_tw: str
    source: int | None
    review_status: str | None = None
    kind: str = ""


@dataclass(frozen=True)
class HistoryRow:
    id: int
    batch: str
    at: str
    actor: str
    action: str
    old_zh_tw: str
    new_zh_tw: str
    note: str
    prev_manual: str | None = None
    prev_checker: str | None = None
    prev_review_status: str | None = None
    new_checker: str | None = None
    new_review_status: str | None = None
    prev_revision: int | None = None
    new_revision: int | None = None
    source_id: int | None = None


@dataclass(frozen=True)
class RevertTicket:
    """顯示記錄或寫入批次當時記下的一次更新，還原時逐項核對（見 ``history_revert``）。"""

    database: str
    entry_id: int
    identity: tuple[str, ...]
    en_us: str
    record: HistoryRow
    batch_size: int  # 同一批次的記錄筆數
    scope: str  # 整個批次的記錄、條目身分與原文的摘要

    def __str__(self) -> str:
        """任務摘要與後台記錄只需要批次，不印出譯文與路徑。"""
        return self.record.batch or f"#{self.record.id}"


@dataclass(frozen=True)
class QualityFilter:
    """Filter the current effective translation using the shared token analyzer."""

    status: str = "all"
    direction: str = "all"
    token_category: str = "all"

    def __post_init__(self) -> None:
        if self.status not in {
            "all",
            "mismatch",
            "consistent",
            "unknown_source",
            "missing_translation",
            "whitespace",
            "species_name",
            "species_format",
            *QUALITY_ADVISORY_STATUSES,
            "foreign_source",
            "source_divergence",
        }:
            raise ValueError(f"未知翻譯品質狀態：{self.status}")
        if self.direction not in {"all", "missing", "extra"}:
            raise ValueError(f"未知 token 不一致方向：{self.direction}")
        if self.token_category not in QUALITY_TOKEN_CATEGORIES:
            raise ValueError(f"未知 token 類別：{self.token_category}")

    @property
    def active(self) -> bool:
        return (
            self.status != "all"
            or self.direction != "all"
            or self.token_category != "all"
        )


@dataclass(frozen=True)
class TimeFilter:
    """UTC half-open time range over one explicitly selected timestamp meaning."""

    kind: str
    start_utc: str | None = None
    end_utc: str | None = None
    unknown_policy: str = "include"
    action: str = "all"

    def __post_init__(self) -> None:
        if self.kind not in {
            "entry_created",
            "translation_created",
            "effective_updated",
            "manual_activity",
        }:
            raise ValueError(f"未知時間類型：{self.kind}")
        if self.unknown_policy not in {"include", "exclude", "only"}:
            raise ValueError(f"未知時間未知值策略：{self.unknown_policy}")
        if self.action not in {"all", "edit", "review", "batch", "revert"}:
            raise ValueError(f"未知歷史操作類型：{self.action}")
        if self.start_utc and self.end_utc and self.start_utc >= self.end_utc:
            raise ValueError("時間區間無效：起始時間必須早於結束時間")


# 條目篩選「智慧校對狀態」的選項 -> 最近一次批次中對應的候選狀態。
SMART_REVIEW_FILTER_GROUPS: dict[str, tuple[str, ...]] = {
    "any": tuple(sorted(MANUAL_EDIT_STATUSES)),
    "applied": (SmartReviewStatus.APPLIED,),
    "invalid": (SmartReviewStatus.INVALID, SmartReviewStatus.INVALID_FORMAT),
    "stale": (SmartReviewStatus.STALE,),
    "needs_context": (SmartReviewStatus.NEEDS_CONTEXT,),
    "no_change": (SmartReviewStatus.NO_CHANGE,),
    "rejected": (SmartReviewStatus.REJECTED,),
}


@dataclass(frozen=True)
class EntryFilter:
    """Immutable resolved query shared by entries, count, paging and batch preview."""

    version: str
    mod_id: str | None = None
    kind: str | None = None
    state: str = "all"
    query: str = ""
    query_field: str = "all"
    source: int | None = None
    review_status: str | None = None
    entry_ids: tuple[int, ...] | None = None
    time: TimeFilter | None = None
    quality: QualityFilter = field(default_factory=QualityFilter)
    sort_by: str = "default"
    include_ids: tuple[int, ...] | None = None
    exclude_ids: tuple[int, ...] = ()
    # 只列最近一次智慧校對批次中處於該狀態群組的條目（鍵見 SMART_REVIEW_FILTER_GROUPS）
    smart_review: str | None = None
    # 整合包版本篩選：只列這些模組識別（該整合包的 KubeJS／FTB 模組，見
    # TranslationDB.pack_mods）；None 為不限。已選模組時以模組為準。
    pack_mod_ids: tuple[str, ...] | None = None
    # 只列原文或生效譯文含 {詞彙} 大括號詞彙（字母或中文，不含 {0}）的條目（觀察哪些被改寫、哪些被保留用）
    has_brace_word: bool = False

    def __post_init__(self) -> None:
        if self.smart_review is not None and (
            self.smart_review not in SMART_REVIEW_FILTER_GROUPS
        ):
            raise ValueError(f"未知智慧校對狀態：{self.smart_review}")
        if self.state not in {"all", "none", "diff", "changed", "manual", "ok", "same"}:
            raise ValueError(f"未知條目狀態：{self.state}")
        if self.query_field not in {"all", "source", "translation", "key", "mod"}:
            raise ValueError(f"未知搜尋欄位：{self.query_field}")
        if self.review_status not in (None, "unreviewed", "reviewed", "legacy_unknown"):
            raise ValueError(f"未知人工審核狀態：{self.review_status}")
        if self.sort_by not in {
            "default",
            "default_desc",
            "entry_newest",
            "entry_oldest",
            "effective_updated_newest",
            "effective_updated_oldest",
            "manual_activity_newest",
            "manual_activity_oldest",
        }:
            raise ValueError(f"未知條目排序：{self.sort_by}")
        if self.pack_mod_ids is not None:
            object.__setattr__(
                self, "pack_mod_ids", tuple(dict.fromkeys(self.pack_mod_ids))
            )
        for name in ("entry_ids", "include_ids", "exclude_ids"):
            values = getattr(self, name)
            if values is not None:
                object.__setattr__(
                    self, name, tuple(dict.fromkeys(int(x) for x in values))
                )


@dataclass(frozen=True)
class ReviewPreviewItem:
    entry_id: int
    mc_version: str
    text: str
    source: int | None
    review_status: str | None
    checker: str | None
    effective_revision: int | None
    manual_text: str | None
    manual_checker: str | None
    manual_review_status: str | None
    manual_revision: int | None
    included: bool
    reason: str


@dataclass(frozen=True)
class BatchReplaceChange:
    entry_id: int
    kind: str
    mc_version: str
    mod_id: str
    key: str
    en_us: str
    old_zh_tw: str
    new_zh_tw: str
    effective_source: int
    effective_checker: str
    effective_review_status: str | None
    effective_revision: int | None
    effective_updated_at: str | None
    manual_zh_tw: str | None
    manual_checker: str | None
    manual_review_status: str | None
    manual_revision: int | None
    is_extra_version: bool = False
    root_entry_id: int | None = None
    old_quality_issues: tuple[str, ...] = ()
    new_quality_issues: tuple[str, ...] = ()
    old_whitespace_note: str = ""
    new_whitespace_note: str = ""
    quality_deltas: tuple[QualityIssueDelta, ...] = ()

    @property
    def quality_worsened(self) -> bool:
        return any(delta.after > delta.before for delta in self.quality_deltas) or bool(
            self.new_whitespace_note and not self.old_whitespace_note
        )

    @property
    def quality_improved(self) -> bool:
        return any(delta.after < delta.before for delta in self.quality_deltas) or bool(
            self.old_whitespace_note and not self.new_whitespace_note
        )

    @property
    def quality_mixed(self) -> bool:
        return self.quality_worsened and self.quality_improved

    @property
    def quality_change_kind(self) -> str:
        if self.quality_mixed:
            return "mixed"
        if self.quality_worsened:
            return "worsened"
        if self.quality_improved:
            return "improved"
        return "unchanged"


@dataclass(frozen=True)
class QualityIssueDelta:
    """Count change for one stable format diagnostic in a replacement."""

    token: str
    direction: str
    before: int
    after: int
    category: str | None = None
    identifier: str | None = None
    display: str | None = None

    @property
    def diagnostic_category(self) -> str:
        if self.category:
            return self.category
        from translation_tool.core.format_tokens import token_category

        return token_category(self.token)

    @property
    def diagnostic_identifier(self) -> str:
        return self.identifier or self.token

    @property
    def display_token(self) -> str:
        if self.display:
            return self.display
        from translation_tool.core.format_diagnostics import format_identifier_label

        return format_identifier_label(
            self.diagnostic_identifier, self.diagnostic_category
        )


@dataclass(frozen=True)
class BatchReplaceSkipped:
    entry_id: int
    mc_version: str
    key: str
    reason: str
    is_extra_version: bool = False


@dataclass(frozen=True)
class BatchReplacePlan:
    database_identity: str
    criteria: EntryFilter
    find_text: str
    replace_text: str
    propagate: bool
    root_ids: tuple[int, ...]
    changes: tuple[BatchReplaceChange, ...]
    skipped: tuple[BatchReplaceSkipped, ...]
    confirmed_quality_worsening: bool = False
    total_unique_entries: int = 0
    extra_version_count: int = 0
    extra_candidate_count: int = 0
    conflict_count: int = 0
    quality_mixed_count: int = 0
    quality_worsened_count: int = 0
    root_changes: tuple[BatchReplaceChange, ...] = ()
    skipped_count_value: int | None = None
    skipped_details_loaded: bool = True

    @property
    def update_count(self) -> int:
        return len(self.changes)

    @property
    def skipped_count(self) -> int:
        if self.skipped_count_value is not None:
            return self.skipped_count_value
        return len(self.skipped)


@dataclass(frozen=True)
class BatchReplaceResult:
    batch_id: str
    updated: int
    skipped: int
    total: int
    # 已寫入人工來源、但生效譯文因來源優先序仍不是新譯文的條目數
    shadowed: int = 0


@dataclass(frozen=True)
class BatchRevertResult:
    reverted: int
    skipped: int
    total: int


@dataclass(frozen=True)
class SmartReviewSnapshot:
    """送給本地智慧校對模型的不可變來源與目前生效譯文快照。"""

    run_id: str
    ordinal: int
    entry_id: int
    kind: str
    mc_version: str
    mod_id: str
    key: str
    en_us: str
    current_zh_tw: str
    effective_source: int | None
    review_status: str | None
    effective_revision: int | None
    context: tuple[dict[str, Any], ...] = ()
    manual_zh_tw: str | None = None
    manual_checker: str | None = None
    manual_review_status: str | None = None
    manual_revision: int | None = None
    # 選取時被去重、套用時一併寫入的同文條目（見 smart_review._dedupe_same_text_rows）
    twin_entry_ids: tuple[int, ...] = ()
    # 條目可信的來源語系（由 entry_origin 還原）；None 代表未知，不得視為 en_us
    source_locale: str | None = None


@dataclass(frozen=True)
class SmartReviewCandidate:
    """已保存的 AI 智慧校對結果；使用者明確套用前都只是候選。"""

    run_id: str
    ordinal: int
    entry_id: int
    kind: str
    mc_version: str
    mod_id: str
    key: str
    en_us: str
    current_zh_tw: str
    effective_source: int | None
    review_status: str | None
    effective_revision: int | None
    context: tuple[dict[str, Any], ...]
    manual_zh_tw: str | None = None
    manual_checker: str | None = None
    manual_review_status: str | None = None
    manual_revision: int | None = None
    decision: str | None = None
    suggested_zh_tw: str | None = None
    issue_types: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    confidence: float | None = None
    reason: str | None = None
    draft_zh_tw: str | None = None
    validation_error: str | None = None
    status: str = SmartReviewStatus.PENDING
    applied_batch: str | None = None
    applied_at: str | None = None
    ai_status: str | None = None
    source_locale: str | None = None


@dataclass(frozen=True)
class SmartReviewMark:
    """最近一次智慧校對批次對單一條目的處理狀態，供條目列顯示。"""

    run_id: str
    status: str
    validation_error: str | None = None


@dataclass(frozen=True)
class SmartReviewRunResult:
    """單次有界智慧校對執行的彙總結果。"""

    run_id: str
    provider: str
    model: str
    selected_count: int
    processed_count: int
    valid_count: int
    invalid_count: int
    request_error_count: int
    no_change_count: int
    suggestion_count: int
    needs_context_count: int
    metrics: dict[str, object] = field(default_factory=dict)
    status: str = "completed"
    # 執行層停止原因；不把所有 HTTP 429 或 provider 文字猜成配額耗盡。
    stop_reason: str | None = None


@dataclass
class EntryDetail:
    entry: EntryRow
    translations: list[TranslationRow] = field(default_factory=list)
    origins: list[EntryOrigin] = field(default_factory=list)
    # 原文欄的可信來源語系（KubeJS／FTB 沒有 en_us 時會以其他語系為原文）；無法確定為 None
    source_locale: str | None = None
    references: list[SourceReference] = field(default_factory=list)
    versions: list[str] = field(default_factory=list)
    # 與 versions 一一對應：KubeJS／FTB 內容的整合包資料夾名稱，其餘為空字串。
    # 同一個遊戲版本可以有多個整合包版本（例如 8.1～8.5 都是 1.21.1），只列遊戲版本會重複。
    version_packs: list[str] = field(default_factory=list)
    same_key: list[SameKeyRow] = field(default_factory=list)
    same_text: list[SameTextRow] = field(default_factory=list)
    history: list[HistoryRow] = field(default_factory=list)
    # 歷史編號 → 還原那次更新的憑據；只有可以還原的操作才有
    revert_tickets: dict[int, RevertTicket] = field(default_factory=dict)
    src_changes: list[SrcChangeRow] = field(default_factory=list)
    # 條目的其他原文（鍵值相同、原文不同）與目前生效譯文；譯文只供流水線查詢
    variants: list[VariantRow] = field(default_factory=list)


@dataclass(frozen=True)
class SrcChangeRow:
    """掃描或寫回時發現的原文變動歷史（主原文維持舊原文，新原文另存為其他原文）。"""

    old_en: str
    new_en: str
    detected_at: str


@dataclass(frozen=True)
class Impact:
    """手動儲存會影響的條目。"""

    entry_id: int
    mc_version: str
    old_zh_tw: str
    old_source: int | None
    is_self: bool


@dataclass(frozen=True)
class ScanItem:
    """掃描 jar 得到的一個項目（原文 + jar 自帶的繁／簡中譯文）。"""

    kind: str
    mod_id: str
    key: str
    en_us: str  # 空字串＝原文未知（例如只匯入了 zh_tw 的翻譯 ZIP），之後掃描 jar 會補上
    zh_tw: str = ""
    zh_cn: str = ""
    source: int | None = None  # zh_tw 的來源代碼；None＝模組自帶繁中
    # 以下欄位只由可安全回寫的外部來源（KubeJS／FTB Quests）填入；
    # 舊有 jar 掃描維持空值，因此不改變既有 positional 建構契約。
    source_path: str = ""
    source_selector: str = ""
    source_hash: str = ""
    source_format: str = ""
    pack_scope: str = ""
    source_locale: str | None = None


@dataclass(frozen=True)
class EntryOrigin:
    """條目與來源檔案／選取器的可追溯身分。"""

    pack_scope: str
    source_kind: str
    source_path: str
    selector: str
    source_hash: str = ""
    format_profile: str = ""
    source_locale: str | None = None


@dataclass(frozen=True)
class SourceReference:
    """跨格式來源引用；引用本身不是可翻譯條目。"""

    pack_scope: str
    source_kind: str
    source_path: str
    selector: str
    target_key: str
    target_mod_id: str = ""
    target_kind: str = "lang"
    target_locale: str = "en_us"
    status: str = "pending"
    detail: str = ""
    target_entry_id: int | None = None
    source_hash: str = ""


@dataclass(frozen=True)
class EffectivePackTranslation:
    """一筆可供外部來源 writer 使用的生效翻譯與精確來源。"""

    entry_id: int
    kind: str
    mod_id: str
    key: str
    en_us: str
    zh_tw: str
    origin: EntryOrigin
    source: int | None = None
    review_status: str | None = None


@dataclass(frozen=True)
class WriteBackItem:
    """翻譯流程要寫回資料庫的譯文。"""

    kind: str
    mod_id: str
    key: str
    en_us: str
    zh_tw: str


@dataclass
class IngestStats:
    new_entries: int = 0
    existing: int = 0  # 條目已存在、原文相同、沒有新增任何譯文
    added_translations: int = 0  # 為既有條目補入新來源譯文
    en_changed: int = 0  # 原文已變動（略過）
    adopted: int = 0  # 原文原本未知，這次補上

    def add(self, other: IngestStats) -> None:
        self.new_entries += other.new_entries
        self.existing += other.existing
        self.added_translations += other.added_translations
        self.en_changed += other.en_changed
        self.adopted += other.adopted


@dataclass
class WriteBackStats:
    written: int = 0  # 目標版本新增的 AI 譯文
    filled_other: int = 0  # 其他版本相同內容的空白被補上
    skipped: int = 0  # 已有同來源譯文而略過
    variant_written: int = 0  # 原文與主原文不同，譯文存成條目的其他原文（變體）


@dataclass(frozen=True)
class VersionStat:
    mc_version: str
    total: int
    manual: int
    jar: int  # 自帶繁中 / 町宮 / i18n / 自訂
    converted: int  # 簡中轉繁
    ai: int
    untranslated: int


@dataclass(frozen=True)
class EffectiveSourceStat:
    """One effective-source bucket for a game version."""

    mc_version: str
    source: int | None
    review_status: str | None
    count: int


@dataclass(frozen=True)
class BulkReviewCandidate:
    """批量審核預覽中的一筆條目快照（確認時逐欄比對，任何變動都要求重新預覽）。"""

    entry_id: int
    mod_id: str
    key: str
    en_us: str
    zh_tw: str
    source: int | None
    checker: str | None
    review_status: str | None
    revision: int | None
    # 同條目的人工譯文（來源 6）快照：生效來源不是人工時，人工譯文仍會被審核覆寫
    manual_zh_tw: str | None = None
    manual_checker: str | None = None
    manual_review_status: str | None = None
    manual_revision: int | None = None


@dataclass(frozen=True)
class BulkReviewPlan:
    """「版本 + 模組 + 目前生效來源」批量審核的預覽結果；來源可不限。"""

    version: str
    source: int | None
    mod_id: str | None
    quality_pass_only: bool
    propagate: bool
    database_identity: str
    candidates: tuple[BulkReviewCandidate, ...]
    # 開啟同步時，每個候選條目的其他版本快照：
    # (候選 entry_id, 會被寫入的其他版本筆數, 其中目前譯文不同（會被取代）的筆數, 狀態摘要)
    # 摘要涵蓋所有原文相同的其他版本的譯文、來源與審核狀態，確認時逐筆比對
    sibling_info: tuple[tuple[int, int, int, str], ...] = ()
    # 類型範圍（None 代表全部類型）；放在最後是為了保留既有欄位的位置參數順序
    kind: str | None = None
    # 模組包版本範圍（模組包身分；None 代表不限）
    pack_scope: str | None = None

    def sibling_totals(self, excluded: Iterable[int] = ()) -> tuple[int, int]:
        """扣掉被排除的條目後，同步會寫入的其他版本筆數與其中會取代不同譯文的筆數。"""
        skip = set(excluded)
        rows = [info for info in self.sibling_info if info[0] not in skip]
        return sum(r[1] for r in rows), sum(r[2] for r in rows)


@dataclass(frozen=True)
class BulkReviewResult:
    batch: str
    reviewed: int  # 被審核的所選版本條目數
    synced: int  # 同步審核的其他版本條目數
    stale_skipped: int  # 確認當下已被其他操作改動而略過的條目數
    ticket: RevertTicket | None = None  # 整批還原的憑據；沒有寫入時為 None
