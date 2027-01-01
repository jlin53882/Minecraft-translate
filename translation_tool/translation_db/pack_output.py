"""把 ModDB 生效譯文安全輸出回 KubeJS／FTB Quests 來源 overlay。

這裡不是另一套翻譯引擎，也不會修改模組包。它只把資料庫中已經有明確
``entry_origin``、且來源 hash 仍相符的生效譯文，交給既有格式 writer 寫入
隔離輸出目錄。KubeJS 輸出是 ``kubejs/`` overlay；FTB Quests 輸出是
``config/ftbquests/quests/`` overlay，兩者不會被誤塞進 Resource Pack。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from translation_tool.core.format_diagnostics import analyze_format_diagnostics
from translation_tool.core.source_locale import (
    locale_from_source_path,
    normalize_source_locale,
)
from translation_tool.plugins.ftbquests.ftbquests_json5 import (
    JSON5_SUFFIX,
    fill_missing_json5_lang,
    read_json5_lang,
)
from translation_tool.plugins.ftbquests.ftbquests_snbt_extractor import walk_snbt_file
from translation_tool.plugins.ftbquests.ftbquests_snbt_inject import (
    patch_lang_snbt_file,
    patch_quest_snbt_file,
)
from translation_tool.plugins.kubejs.kubejs_tooltip_inject import inject
from translation_tool.translation_db.content_identity import content_mod_value
from translation_tool.translation_db.managed_kubejs import (
    MANAGED_DIR,
    ManagedFile,
    ManagedKubejsError,
    RestoredFile,
    content_hash,
    load_managed_files,
    managed_status,
    restore_managed_files,
    value_hash,
    write_managed_files,
)
from translation_tool.translation_db.mod_provided import (
    ModTranslation,
    is_foreign_source,
    mod_translations,
    provided_digest,
    provided_lang_values,
    provides_translation,
)
from translation_tool.translation_db.models import EffectivePackTranslation
from translation_tool.translation_db.pack_sources import (
    PackScanResult,
    pack_scope_for_root,
    scan_pack_sources,
)
from translation_tool.translation_db.repository import TranslationDB
from translation_tool.translation_db.schema import (
    KIND_FTB_QUEST_LANG,
    KIND_FTB_QUESTS,
    KIND_KUBEJS_LANG,
    KIND_KUBEJS_SCRIPT,
    KIND_LANG,
)
from translation_tool.utils.cancellation import raise_if_cancelled

OUTPUT_OWNERSHIP_MARKER = ".minecraft-translate-overlay.json"
_OUTPUT_OWNERSHIP_SCHEMA = "minecraft_translate.pack_overlay.v1"
# 標記檔中「輸出當時模組包沒有這個檔案」的基準值
BASE_MISSING = ""
_OVERLAY_SUFFIXES = frozenset({".json", ".json5", ".js", ".snbt"})
_QUEST_FIELD = re.compile(r"(?:^|\.)(title|subtitle|description(?:\[\d+\])?)$")
_QUEST_ID = re.compile(r"\|id:(.+)$")
_KUBEJS_LANG_SELECTOR = re.compile(
    r"^ClientEvents\.lang\[(?P<locale>[^\]]+)\]"
    r"(?:\[(?P<namespace>[^\]]+)\])?\.event\.add\["
)
_KUBEJS_LANG_KINDS = frozenset({KIND_LANG, KIND_KUBEJS_LANG})
_FTB_KINDS = frozenset({KIND_FTB_QUESTS, KIND_FTB_QUEST_LANG})
# 部分輸出時，來源檔本來就有、且與本次寫入無關的掃描問題：該欄位維持原文並列入報告
_UNTRANSLATED_SOURCE_REASONS = frozenset({"ftb_component_json_unsupported"})


class PackOutputError(RuntimeError):
    """來源過期、格式衝突或輸出契約不成立時拒絕產出。

    ``report`` 為拒絕當下的報告（部分輸出模式才附上），供呼叫端列出每一組的原因。
    """

    def __init__(self, message: str, report: PackOutputReport | None = None) -> None:
        super().__init__(message)
        self.report = report


# 掃描器已容錯、不影響匯入與輸出的來源警告
_RECOVERED_ISSUES = frozenset({"snbt_trailing_braces_ignored"})


@dataclass(frozen=True)
class SkippedOutputGroup:
    """部分輸出時整組略過的目標檔；同一目標的所有來源一起處理，不會只寫一半。"""

    target: str
    sources: tuple[str, ...]
    category: str
    reasons: tuple[str, ...]
    entries: int
    # 其中同一段文字已由其他可發布的來源輸出（例如任務檔已合併成單一語系檔）的筆數
    superseded: int = 0
    # 有譯文的各筆文字識別，供最後決定發布內容後重算 ``superseded``
    texts: tuple[tuple[str, str, str, str], ...] = field(default=(), repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "sources": list(self.sources),
            "category": self.category,
            "reasons": list(self.reasons),
            "entries": self.entries,
            "superseded": self.superseded,
            "next_step": _SKIP_NEXT_STEPS[self.category],
        }


SKIP_SOURCE_MISSING = "source_missing"
SKIP_SOURCE_CHANGED = "source_changed"
SKIP_SOURCE_UNREADABLE = "source_unreadable"
SKIP_CONFLICT = "conflict"
SKIP_UNSUPPORTED = "unsupported"
SKIP_VERIFY_FAILED = "verify_failed"
_SKIP_NEXT_STEPS = {
    SKIP_SOURCE_MISSING: "來源檔已不在模組包內；確認是否已合併或移除，仍需要時重新掃描",
    SKIP_SOURCE_CHANGED: "來源檔內容與掃描時不同；重新掃描模組包後再輸出",
    SKIP_SOURCE_UNREADABLE: "來源檔讀不到或無法解析；修正該檔後重新掃描模組包",
    SKIP_CONFLICT: "同一目標有互相矛盾的內容；確認來源與譯文後重新掃描",
    SKIP_UNSUPPORTED: "來源格式沒有對應的輸出方式；維持原文",
    SKIP_VERIFY_FAILED: "寫入後重讀驗證未通過；依原因修正譯文或來源後再輸出",
}


@dataclass
class PackOutputReport:
    """輸出預覽／結果；不把不支援內容冒充成已套用。"""

    pack_scope: str
    output_root: str
    dry_run: bool
    entries_considered: int = 0
    entries_applied: int = 0
    entries_verified: int = 0
    files_written: int = 0
    source_files_checked: int = 0
    entries_reparsed: int = 0
    entries_rescan_verified: int = 0
    mod_provided_skipped: int = 0  # 外語來源且模組已有繁中，不寫入 overlay 的鍵
    # 資料庫有模組譯文，但資源包與模組 jar 都沒有該鍵，改由 overlay 寫入模組譯文的鍵
    mod_provided_unconfirmed: int = 0
    # 略過的鍵所屬命名空間，以及遊戲會載入的繁中內容雜湊；部署時必須相同
    provided_namespaces: list[str] = field(default_factory=list)
    provided_sha256: str = ""
    # 輸出判斷依據的來源檔，包含最後略過的鍵（相對模組包根目錄）→ 輸出開始時的雜湊；部署時必須相同
    source_sha256: dict[str, str] = field(default_factory=dict, repr=False)
    mod_provided_retained: int = 0  # 其中仍在來源模組包既有 zh_tw 裡的鍵
    # 讀不到、無法確認是否仍有這些鍵的既有 zh_tw（只列不寫入的目標檔）
    mod_provided_unchecked: list[str] = field(default_factory=list)
    # 部署後被手動修改、保留模組包現況的腳本與鍵（``檔案:鍵``），不論本次有沒有候選譯文
    manual_kept: list[str] = field(default_factory=list)
    managed_removed: int = 0  # 先前由本工具寫入、本次不再提供而移除的鍵
    # 先前部署過、但本次沒有候選或整組略過的檔案；維持模組包現狀
    managed_untouched: list[str] = field(default_factory=list)
    # 先前部署過、之後被使用者刪除的檔案
    managed_deleted: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    stale_sources: list[str] = field(default_factory=list)
    unapplied: list[str] = field(default_factory=list)
    # 未審核的 AI 譯文數字或方向與原文衝突，維持原文的條目（``來源檔:鍵``）
    held_back: list[str] = field(default_factory=list)
    # 上面的條目中，錯的舊譯文還留在模組包既有檔案、而這次沒有輸出該檔的
    held_back_left: list[str] = field(default_factory=list)
    # 以下只在部分輸出模式使用
    skipped_groups: list[SkippedOutputGroup] = field(default_factory=list)
    untranslated_fields: list[str] = field(default_factory=list)
    unreadable_sources: list[str] = field(default_factory=list)  # 單一組的判定用
    # 模組包已有部署紀錄：沒有候選譯文時仍要輸出，才能更新紀錄
    has_deployment_records: bool = False

    @property
    def status(self) -> str:
        """``failed``／``empty``（沒有內容可發布）／``partial``／``complete``。"""
        if not self.ok:
            return "failed"
        if self.skipped_groups or self.untranslated_fields:
            return "partial" if self.entries_verified else "empty"
        if self.entries_considered or self.has_deployment_records:
            return "complete"
        return "empty"

    @property
    def ok(self) -> bool:
        return not (
            self.unsupported or self.conflicts or self.stale_sources or self.unapplied
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "pack_scope": self.pack_scope,
            "output_root": self.output_root,
            "dry_run": self.dry_run,
            "entries_considered": self.entries_considered,
            "entries_applied": self.entries_applied,
            "entries_verified": self.entries_verified,
            "files_written": self.files_written,
            "source_files_checked": self.source_files_checked,
            "entries_reparsed": self.entries_reparsed,
            "entries_rescan_verified": self.entries_rescan_verified,
            "mod_provided_skipped": self.mod_provided_skipped,
            "mod_provided_unconfirmed": self.mod_provided_unconfirmed,
            "provided_namespaces": list(self.provided_namespaces),
            "provided_sha256": self.provided_sha256,
            "mod_provided_retained": self.mod_provided_retained,
            "mod_provided_unchecked": list(self.mod_provided_unchecked),
            "manual_kept": list(self.manual_kept),
            "managed_removed": self.managed_removed,
            "managed_untouched": list(self.managed_untouched),
            "managed_deleted": list(self.managed_deleted),
            "held_back": list(self.held_back),
            "held_back_left": list(self.held_back_left),
            "unsupported": list(self.unsupported),
            "conflicts": list(self.conflicts),
            "stale_sources": list(self.stale_sources),
            "unapplied": list(self.unapplied),
            "skipped_groups": [group.as_dict() for group in self.skipped_groups],
            "untranslated_fields": list(self.untranslated_fields),
            "status": self.status,
            "ok": self.ok,
        }


@dataclass(frozen=True)
class _PlannedTranslation:
    item: EffectivePackTranslation
    target: str
    value: str


@dataclass(frozen=True)
class _PackView:
    """模組包來源；本工具部署過的 KubeJS 檔案改讀還原後的內容，其餘直接讀模組包。"""

    root: Path
    restored_root: Path
    managed: dict[str, ManagedFile]
    restored: dict[str, RestoredFile]
    baseline: dict[str, str]

    @classmethod
    def open(cls, root: Path, restored_root: Path) -> _PackView:
        kubejs = root / "kubejs"
        # 先記下雜湊再讀內容：之後才發生的修改會和基準不同，部署時列為衝突
        baseline = _baseline_hashes(root)
        try:
            managed = load_managed_files(kubejs)
            restored = restore_managed_files(kubejs, managed)
        except ManagedKubejsError as exc:
            raise PackOutputError(str(exc)) from exc
        for relative, source in restored.items():
            if source.content is not None:
                path = restored_root / "kubejs" / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(source.content)
        return cls(root, restored_root, managed, restored, baseline)

    def base_hash(self, relative: str) -> str:
        """輸出開始時模組包裡該檔案的雜湊；當時不存在就是 ``BASE_MISSING``。"""
        return self.baseline.get(os.path.normcase(relative), BASE_MISSING)

    def kubejs_file(self, relative: str) -> Path:
        """來源檔位置；由本工具新建的檔案在來源中不存在，回傳的路徑也不存在。"""
        path = safe_pack_path(self.root / "kubejs", relative)
        if _safe_relative(relative) in self.restored:
            return self.restored_root / "kubejs" / _safe_relative(relative)
        return path

    def shown(self, source: Path) -> Path:
        """報告用的路徑：還原後的暫存檔顯示成模組包裡的位置。"""
        return self.root / source.relative_to(self.base_of(source))

    def base_of(self, source: Path) -> Path:
        return (
            self.restored_root
            if source.is_relative_to(self.restored_root)
            else self.root
        )


def _baseline_hashes(root: Path) -> dict[str, str]:
    """overlay 可能取代的檔案（語系、腳本、任務與部署紀錄）目前的雜湊。"""
    return {
        os.path.normcase(path.relative_to(root).as_posix()): _sha256(path)
        for folder in (root / "kubejs", root / "config" / "ftbquests")
        for path in folder.rglob("*")
        if path.is_file()
        and (path.suffix.lower() in _OVERLAY_SUFFIXES or MANAGED_DIR in path.parts)
    }


def export_pack_overlay(
    db: TranslationDB,
    pack_root: str | Path,
    version: str,
    output_root: str | Path,
    *,
    pack_scope: str | None = None,
    dry_run: bool = False,
    allowed_kinds: frozenset[str] | set[str] | None = None,
    progress: Callable[[str], None] | None = None,
    allow_partial: bool = False,
    source_issues: Iterable[dict[str, str]] = (),
    resource_pack: str | Path | None = None,
) -> PackOutputReport:
    """輸出生效譯文 overlay，不修改來源模組包或資料庫。

    ``resource_pack`` 是要與 overlay 一起部署的資源包 ZIP，用來確認模組譯文確實由它提供；
    未指定時改看模組包目前啟用的資源包（見 ``mod_provided``）。

    ``dry_run`` 會完整執行規劃、來源驗證、寫入與重掃描驗證，但只寫進系統暫存目錄、
    不發布到 ``output_root``；預覽通過代表正式輸出會走同一條驗證路徑。
    ``progress`` 接收各階段的人類可讀訊息，供畫面日誌顯示。

    ``output_root`` 是專用輸出目錄，成功後會包含零或多個：

    * ``kubejs/``：腳本 patch 與 KubeJS assets lang。
    * ``config/ftbquests/quests/``：FTB Quests SNBT overlay。
    * ``kubejs/.minecraft-translate/``：本工具寫入內容的紀錄（見 ``managed_kubejs``），
      要跟 ``kubejs/`` 一起部署，下次輸出才分得出舊譯文與來源內容。

    Resource Pack 打包器不會自動收集這些目錄；呼叫端必須依部署類型另行
    包裝，避免把 Config／腳本內容偽裝成 Resource Pack。

    預設任何一個來源有問題就整批拒絕。``allow_partial=True`` 時以目標檔為單位分組：
    有問題的整組略過並記在 ``skipped_groups``，其餘照常驗證；有略過時發布到
    ``<output_root>-partial``，不動上一份完整輸出，全部略過則視為失敗。
    ``source_issues`` 是呼叫端掃描整個模組包得到的問題，部分輸出時一併列為未翻譯。
    """
    root = Path(pack_root).expanduser().resolve()
    output = Path(output_root).expanduser().resolve()
    if not root.is_dir():
        raise PackOutputError(f"模組包根目錄不存在：{root}")
    if resource_pack and not Path(resource_pack).is_file():
        raise PackOutputError(f"找不到要一起部署的資源包 ZIP：{resource_pack}")
    if not dry_run:
        scope = str(pack_scope or pack_scope_for_root(root))
        targets = [output]
        if allow_partial:
            targets.append(output.with_name(f"{output.name}-partial"))
        for target in targets:
            _recover_interrupted_publish(target, root, scope, progress)
    with tempfile.TemporaryDirectory(prefix="pack-output-source-") as temp:
        return _export_from_view(
            db,
            _PackView.open(root, Path(temp).resolve()),
            version,
            output,
            pack_scope=pack_scope,
            dry_run=dry_run,
            allowed_kinds=allowed_kinds,
            progress=progress,
            allow_partial=allow_partial,
            source_issues=source_issues,
            resource_pack=Path(resource_pack) if resource_pack else None,
        )


def _export_from_view(
    db: TranslationDB,
    pack: _PackView,
    version: str,
    output: Path,
    *,
    pack_scope: str | None,
    dry_run: bool,
    allowed_kinds: frozenset[str] | set[str] | None,
    progress: Callable[[str], None] | None,
    allow_partial: bool,
    source_issues: Iterable[dict[str, str]],
    resource_pack: Path | None,
) -> PackOutputReport:
    root = pack.root
    scope = pack_scope or pack_scope_for_root(root)
    if allow_partial:
        # 是否改發布到 ``-partial`` 要規劃後才知道；管理身分在決定發布位置時才檢查
        _validate_output_boundary(root, output)
    else:
        _validate_output_destination(root, output, scope)
    report = PackOutputReport(str(scope), str(output), bool(dry_run))
    _record_manual_state(pack, report, progress)
    items = db.effective_pack_translations(version, scope)
    if allowed_kinds is not None:
        selected_kinds = frozenset(allowed_kinds)
        items = [
            item
            for item in items
            if item.kind in selected_kinds or item.origin.source_kind in selected_kinds
        ]
    report.entries_considered = len(items)
    candidates = items  # 擋下的條目不寫入，但部署紀錄仍要知道這次考慮過它們
    items, held = _hold_back_conflicts(db, items, report, progress)
    report.has_deployment_records = bool(pack.managed)
    _note(progress, f"📋 overlay 規劃：候選 {len(items):,} 筆")
    plans, clearable = _plan_from_valid_sources(
        pack, items, held, report, source_issues if allow_partial else None, progress
    )
    # 先驗證全部來源再排除：被排除的計畫所引用的來源過期時，同樣不可發布。
    plans = _drop_mod_provided(
        db,
        pack,
        version,
        plans,
        report,
        progress,
        allow_partial=allow_partial,
        resource_pack=resource_pack,
    )
    plans = _drop_manual_edits(pack, plans)
    if allow_partial:
        plans = _drop_invalid_lang_keys(plans, report)
        plans = _isolate_failing_groups(pack, version, plans, report, progress)
        output = _resolve_partial_destination(root, output, scope, plans, report)
        if report.skipped_groups or report.untranslated_fields:
            _note(progress, _partial_summary(report))

    if dry_run:
        stage = Path(tempfile.mkdtemp(prefix="pack-output-preview-"))
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(
            tempfile.mkdtemp(prefix=f".{output.name}.stage-", dir=output.parent)
        )
    try:
        _note(progress, "✍️ 寫入暫存輸出")
        report.entries_applied = _write_plan(pack, stage, plans, report)
        _clear_held_values(pack, stage, clearable)
        if not report.ok:
            raise PackOutputError(_format_report_error(report))
        raise_if_cancelled()
        _note(progress, "🔁 重掃描驗證輸出內容")
        _verify_stage_with_rescan(
            pack, stage, version, plans, report, allow_partial=allow_partial
        )
        if not report.ok:
            raise PackOutputError(_format_report_error(report))
        _note(
            progress,
            f"✅ 重掃描驗證通過：{report.entries_rescan_verified:,} 筆",
        )
        _restage_managed_files(
            pack, stage, (candidates, clearable), plans, report, progress
        )
        _note_held_values_left(pack, stage, held, report, progress)
        report.files_written = sum(
            path.is_file() and MANAGED_DIR not in path.parts
            for path in stage.rglob("*")
        )
        if report.status == "empty":
            raise PackOutputError(_format_all_skipped(report), report)
        if dry_run:
            report.entries_applied = len(plans)
            return report
        raise_if_cancelled()
        _write_output_ownership_marker(stage, pack, scope, report)
        _note(progress, f"📤 發布到輸出目錄：{output}")
        _publish_stage(stage, output, root, scope)
        return report
    except PackOutputError:
        raise
    except (
        OSError,
        UnicodeError,
        ValueError,
        RuntimeError,
        TypeError,
        KeyError,
    ) as exc:
        raise PackOutputError(f"輸出 overlay 失敗，未修改來源：{exc}") from exc
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _plan_from_valid_sources(
    pack: _PackView,
    items: list[EffectivePackTranslation],
    held: list[EffectivePackTranslation],
    report: PackOutputReport,
    source_issues: Iterable[dict[str, str]] | None,
    progress: Callable[[str], None] | None,
) -> tuple[list[_PlannedTranslation], list[EffectivePackTranslation]]:
    """規劃輸出並驗證來源檔；回傳（計畫, 來源已驗證、可以清掉舊值的擋下條目）。

    ``source_issues`` 為 ``None`` 表示不允許部分輸出：任何來源有問題就整批停止。
    """
    if source_issues is not None:
        plans = _plan_publishable_groups(pack, items, held, report, source_issues)
    else:
        plans = _make_plan(pack, items, report)
        _note(progress, f"🔍 驗證來源檔：計畫 {len(plans):,} 筆")
        _validate_sources(pack, [*plans, *_source_checks(held)], report)
        if not report.ok:
            raise PackOutputError(_format_report_error(report))
    _note(progress, f"✅ 來源檔驗證通過：{report.source_files_checked:,} 個檔案")
    skipped = {group.target.casefold() for group in report.skipped_groups}
    clearable = [i for i in held if _output_group(i).casefold() not in skipped]
    report.source_sha256 = _planned_source_hashes(
        pack, [*plans, *_source_checks(clearable)]
    )
    return plans, clearable


def _note(progress: Callable[[str], None] | None, message: str) -> None:
    if progress is not None:
        progress(message)


def _output_group(item: EffectivePackTranslation) -> str:
    """寫進同一個實際輸出檔的來源屬於同一組，必須一起通過或一起略過。"""
    origin = item.origin
    path = overlay_target_path(
        KIND_KUBEJS_LANG if _is_kubejs_lang_origin(origin) else origin.source_kind,
        origin.source_path,
        format_profile=origin.format_profile,
    )
    return path or f"unsupported:{origin.source_kind}/{origin.source_path}"


def _plan_publishable_groups(
    pack: _PackView,
    items: list[EffectivePackTranslation],
    held: list[EffectivePackTranslation],
    report: PackOutputReport,
    source_issues: Iterable[dict[str, str]],
) -> list[_PlannedTranslation]:
    """逐組規劃並驗證來源；不合格的整組記入 ``skipped_groups``，回傳其餘計畫。

    ``held`` 是擋下的條目：不產生計畫，但它們的來源變動時同一組一樣不可發布。
    """
    unreadable: dict[str, _UnreadableSource] = {}
    unreadable_files: dict[str, tuple[str, str]] = {}
    for issue in source_issues:
        if issue.get("reason") in _RECOVERED_ISSUES:
            continue
        text = _untranslated_text(issue, pack.root)
        if not source_is_unreadable(issue):
            _record_untranslated(report, text)
            continue
        found = _unreadable_target(pack.root, issue)
        source = _issue_source(issue, pack.root)
        unreadable_files[text] = (source, found[0] if found else source)
        if found is not None:
            target, locale = found
            # 同一目標有多個壞檔時，保留英文來源的那一筆：它一定影響整組
            if target not in unreadable or locale == "en_us":
                unreadable[target] = _UnreadableSource(
                    locale, text, _may_hold_scripts(issue)
                )
    groups: dict[str, list[EffectivePackTranslation]] = defaultdict(list)
    names: dict[str, str] = {}
    held_ids = {id(item) for item in held}
    for item in [*items, *held]:
        target = _output_group(item)
        # 不分大小寫的檔案系統上，只差大小寫的目標是同一個檔案
        groups[names.setdefault(target.casefold(), target)].append(item)
    kept: list[_PlannedTranslation] = []
    skipped: list[tuple[str, list[EffectivePackTranslation], PackOutputReport]] = []
    for target, group_items in groups.items():
        probe = PackOutputReport(report.pack_scope, report.output_root, True)
        plans: list[_PlannedTranslation] = []
        probe.unreadable_sources.extend(
            _unreadable_reasons(target, group_items, unreadable)
        )
        try:
            plans = _make_plan(
                pack, [i for i in group_items if id(i) not in held_ids], probe
            )
            checks = _source_checks([i for i in group_items if id(i) in held_ids])
            _validate_sources(pack, [*plans, *checks], probe)
        except PackOutputError as exc:
            # 來源路徑不安全（symlink、junction、越界）：只略過這一組
            probe.stale_sources.append(str(exc))
        except OSError as exc:
            # 檔案存在但讀不到（權限、磁碟錯誤）：同樣只略過這一組
            probe.unreadable_sources.append(f"{target}：{exc}")
        report.source_files_checked += probe.source_files_checked
        if probe.ok and not probe.unreadable_sources:
            kept.extend(plans)
        else:
            skipped.append((target, group_items, probe))
    published = {_text_identity(plan.item) for plan in kept}
    for target, group_items, probe in skipped:
        report.skipped_groups.append(
            _skipped_group(pack, target, group_items, probe, published)
        )
    targets = {_output_group(plan.item).casefold() for plan in kept}
    _report_unreadable_files(report, unreadable_files, targets)
    return kept


def _report_unreadable_files(
    report: PackOutputReport,
    files: dict[str, tuple[str, str]],
    published_targets: set[str],
) -> None:
    """列出整個讀不到、又沒有出現在任何略過組的來源檔（例如資料庫還沒有它的條目）。

    目標仍由其他來源正常輸出時（英文正常、只有某個外語檔壞掉），沒有整檔內容被略過，
    只列為維持原文。
    """
    listed = {reason for group in report.skipped_groups for reason in group.reasons}
    for text, (source, target) in files.items():
        if target in published_targets:
            _record_untranslated(report, text)
        elif text not in listed:
            report.skipped_groups.append(
                SkippedOutputGroup(
                    source, (source,), SKIP_SOURCE_UNREADABLE, (text,), 0
                )
            )


def source_is_unreadable(issue: dict[str, str]) -> bool:
    """掃描問題是否代表整個來源檔（或連結資料夾）讀不到，而不是單一欄位的問題。"""
    return (
        issue.get("status") == "parse_failed"
        or issue.get("reason") == "source_link_skipped"
    )


def _unreadable_target(
    pack_root: Path, issue: dict[str, str]
) -> tuple[str, str | None] | None:
    """掃描時整個讀不到的來源檔（或連結資料夾）會影響哪個輸出目標，以及它的語系。"""
    if not source_is_unreadable(issue):
        return None
    try:
        relative = Path(issue.get("source_archive", "")).relative_to(pack_root)
    except ValueError:
        return None
    path = relative.as_posix()
    quests, scripts = "config/ftbquests/quests/", "kubejs/"
    if path.startswith(quests):
        target = quests + _ftb_lang_target(path.removeprefix(quests))
    elif path.startswith(scripts):
        inner = path.removeprefix(scripts)
        is_lang = relative.suffix.lower() == ".json" and relative.parent.name == "lang"
        target = scripts + (_kubejs_lang_target(inner) if is_lang else inner)
    else:
        return None
    return target.casefold(), locale_from_source_path(path)


class _UnreadableSource(NamedTuple):
    """掃描時讀不到的來源：語系（資料夾與腳本為 ``None``）、說明、是否可能含有腳本。"""

    locale: str | None
    text: str
    may_hold_scripts: bool


def _may_hold_scripts(issue: dict[str, str]) -> bool:
    """讀不到的是腳本，或是可能放有腳本的資料夾。"""
    path = issue.get("source_archive", "")
    return path.lower().endswith(".js") or not os.path.isfile(path)


def _unreadable_reasons(
    target: str,
    items: list[EffectivePackTranslation],
    unreadable: dict[str, _UnreadableSource],
) -> list[str]:
    """這一組因來源讀不到而不可發布的原因。

    英文來源壞掉時掃描會改用其他語系，輸出會拿錯原文；英文來源正常、只有其他語系的檔案
    壞掉時不影響這一組。連結資料夾沒有被掃描，底下的目標都算受影響。
    """
    name = target.casefold()
    scope = _locale_scope(name)
    foreign_script = any(
        _is_kubejs_js_origin(item.origin)
        and item.origin.source_locale not in {None, "", "en_us"}
        for item in items
    )
    foreign = any(
        item.origin.source_locale not in {None, "", "en_us"} for item in items
    )
    return [
        source.text
        for path, source in unreadable.items()
        if (
            (name == path or name.startswith(f"{path}/"))
            and (foreign or source.locale in {None, "en_us"})
        )
        # 來源語系以整個命名空間（或整個任務語系資料夾）為單位選擇：先用英文，沒有英文才比較
        # 各語系的筆數。同範圍內少讀任何一個語系檔，改用其他語系的目標都可能拿錯原文
        or (foreign and scope is not None and scope == _locale_scope(path))
        # 腳本內的語系文字跨腳本選擇來源語系，讀不到的腳本或資料夾可能就有英文那一份
        or (foreign_script and path.startswith("kubejs/") and source.may_hold_scripts)
    ]


def _locale_scope(target: str) -> str | None:
    """選擇來源語系的範圍；不是語系檔的目標回傳 ``None``。"""
    parts = target.split("/")
    if parts[:2] == ["kubejs", "assets"] and len(parts) > 3:
        return "/".join(parts[:3])
    quests = "config/ftbquests/quests/lang/"
    return quests if target.startswith(quests) else None


def _text_identity(item: EffectivePackTranslation) -> tuple[str, str, str, str]:
    """跨來源檔辨識同一段文字：內容種類、命名空間、不含檔案位置的鍵與原文。"""
    if item.origin.source_kind == KIND_FTB_QUEST_LANG:
        key = _ftb_lang_update_key(item.origin.selector) or item.key
    else:
        key = item.key
    return item.origin.source_kind, _namespace(item), key, item.en_us


def _skipped_group(
    pack: _PackView,
    target: str,
    items: list[EffectivePackTranslation],
    probe: PackOutputReport,
    published: set[tuple[str, str, str, str]],
) -> SkippedOutputGroup:
    translated = [
        item for item in items if item.zh_tw.strip() and item.zh_tw != item.en_us
    ]
    texts = tuple(_text_identity(item) for item in translated)
    if probe.unreadable_sources:
        category = SKIP_SOURCE_UNREADABLE
    elif probe.unsupported:
        category = SKIP_UNSUPPORTED
    elif probe.conflicts:
        category = SKIP_CONFLICT
    elif probe.stale_sources:
        missing = any(_source_is_missing(pack, item) for item in items)
        category = SKIP_SOURCE_MISSING if missing else SKIP_SOURCE_CHANGED
    else:
        category = SKIP_VERIFY_FAILED
    reasons = (
        *probe.unreadable_sources,
        *probe.unsupported,
        *probe.conflicts,
        *probe.stale_sources,
        *probe.unapplied,
    )
    return SkippedOutputGroup(
        target=target,
        sources=tuple(sorted({item.origin.source_path for item in items})),
        category=category,
        reasons=tuple(dict.fromkeys(reasons)),
        entries=len(translated),
        superseded=sum(text in published for text in texts),
        texts=texts,
    )


def _source_is_missing(pack: _PackView, item: EffectivePackTranslation) -> bool:
    try:
        return not _source_path(pack, item).is_file()
    except PackOutputError:
        return False  # 路徑不安全，不是檔案不存在


def _isolate_failing_groups(
    pack: _PackView,
    version: str,
    plans: list[_PlannedTranslation],
    report: PackOutputReport,
    progress: Callable[[str], None] | None,
) -> list[_PlannedTranslation]:
    """先整批試寫；有失敗才逐組試寫，只留下能獨立通過寫入與重掃描的組。"""
    if not plans:
        _update_superseded(report, plans)
        return plans
    whole = _trial_stage(pack, version, plans, report)
    if whole.ok:
        for text in whole.untranslated_fields:
            _record_untranslated(report, text)
        _update_superseded(report, plans)
        return plans
    groups: dict[str, list[_PlannedTranslation]] = defaultdict(list)
    for plan in plans:
        groups[_output_group(plan.item).casefold()].append(plan)
    _note(progress, f"🔎 有目標驗證未通過，逐組檢查 {len(groups):,} 個目標檔")
    kept: list[_PlannedTranslation] = []
    failed: list[tuple[list[_PlannedTranslation], PackOutputReport]] = []
    for group in groups.values():
        raise_if_cancelled()
        probe = _trial_stage(pack, version, group, report)
        if probe.ok:
            kept.extend(group)
            for text in probe.untranslated_fields:
                _record_untranslated(report, text)
        else:
            failed.append((group, probe))
    published = {_text_identity(plan.item) for plan in kept}
    _update_superseded(report, kept)
    for group, probe in failed:
        items = [plan.item for plan in group]
        report.skipped_groups.append(
            _skipped_group(pack, _output_group(items[0]), items, probe, published)
        )
    return kept


def _update_superseded(
    report: PackOutputReport, plans: list[_PlannedTranslation]
) -> None:
    """依最後要發布的內容重算先前略過的組有幾筆已由其他檔案輸出。

    代為輸出的計畫之後仍可能被排除（模組已提供譯文、試寫失敗）。
    """
    published = {_text_identity(plan.item) for plan in plans}
    report.skipped_groups[:] = [
        replace(group, superseded=sum(text in published for text in group.texts))
        for group in report.skipped_groups
    ]


def _trial_stage(
    pack: _PackView,
    version: str,
    plans: list[_PlannedTranslation],
    report: PackOutputReport,
) -> PackOutputReport:
    """在系統暫存目錄試寫並重掃描；回傳獨立報告，不影響正式報告的計數。"""
    probe = PackOutputReport(report.pack_scope, report.output_root, True)
    with tempfile.TemporaryDirectory(prefix="pack-output-trial-") as temp:
        stage = Path(temp)
        try:
            _write_plan(pack, stage, plans, probe)
            if probe.ok:
                _verify_stage_with_rescan(
                    pack, stage, version, plans, probe, allow_partial=True
                )
        except (PackOutputError, OSError, UnicodeError, ValueError) as exc:
            probe.unapplied.append(f"寫入失敗：{exc}")
    return probe


def _record_untranslated(report: PackOutputReport, text: str) -> None:
    if text not in report.untranslated_fields:
        report.untranslated_fields.append(text)


def _issue_source(issue: dict[str, str], root: Path) -> str:
    source = issue.get("source_path") or issue.get("source_archive") or "來源"
    try:
        return Path(source).relative_to(root).as_posix()
    except ValueError:
        return source


def _untranslated_text(issue: dict[str, str], root: Path) -> str:
    """問題的顯示文字；路徑相對於掃描的資料夾，試寫與重掃描的暫存副本才會得到同一筆。"""
    source = _issue_source(issue, root)
    return f"{source} {issue.get('detail', '')} ({issue.get('reason', '')})"


def _resolve_partial_destination(
    pack_root: Path,
    output: Path,
    scope: str,
    plans: list[_PlannedTranslation],
    report: PackOutputReport,
) -> Path:
    """決定發布位置：有內容沒輸出時另存 ``-partial``，沒有可發布內容時拒絕。"""
    if not report.skipped_groups and not report.untranslated_fields:
        _validate_output_destination(pack_root, output, scope)
        return output
    if not plans:
        raise PackOutputError(_format_all_skipped(report), report)
    partial = output.with_name(f"{output.name}-partial")
    _validate_output_destination(pack_root, partial, scope)
    report.output_root = str(partial)
    return partial


def _partial_summary(report: PackOutputReport) -> str:
    lost = sum(group.entries - group.superseded for group in report.skipped_groups)
    return (
        f"⚠️ 部分輸出：略過 {len(report.skipped_groups):,} 個目標檔"
        f"（{lost:,} 筆譯文沒有輸出）、{len(report.untranslated_fields):,} 個欄位維持原文；"
        f"發布位置 {report.output_root}"
    )


def _format_all_skipped(report: PackOutputReport) -> str:
    if not report.entries_considered:
        return (
            "沒有可發布的內容，未產生 overlay；資料庫沒有這個模組包與版本的譯文，"
            "請確認模組包、版本與來源類型"
        )
    details = "；".join(
        f"{group.target}（{group.category}）" for group in report.skipped_groups[:5]
    )
    return (
        f"沒有可發布的內容，未產生 overlay；略過 {len(report.skipped_groups):,} 個目標檔"
        f"、{len(report.untranslated_fields):,} 個欄位維持原文：{details}"
    )


def _hold_back_conflicts(
    db: TranslationDB,
    items: list[EffectivePackTranslation],
    report: PackOutputReport,
    progress: Callable[[str], None] | None,
) -> tuple[list[EffectivePackTranslation], list[EffectivePackTranslation]]:
    """分出數字或方向與原文衝突的未審核 AI 譯文：不輸出，並列入報告。"""
    kept, held = [], []
    for item in items:
        if item.source is not None and db.is_untrusted_conflict(
            item.mod_id, item.source, item.review_status, item.en_us, item.zh_tw
        ):
            report.held_back.append(f"{item.origin.source_path}:{item.key}")
            held.append(item)
        else:
            kept.append(item)
    if report.held_back:
        _note(
            progress,
            f"⚠️ {len(report.held_back):,} 筆未審核的 AI 譯文數字或方向與原文不符，"
            "不寫入輸出；請到條目校對確認或重新翻譯",
        )
    return kept, held


def _source_checks(
    held: list[EffectivePackTranslation],
) -> list[_PlannedTranslation]:
    """擋下的條目不寫入，但輸出內容仍依它們的原文判斷，來源檔要一起驗證。"""
    return [_PlannedTranslation(item, "", "") for item in held]


def _held_files(
    held: list[EffectivePackTranslation],
) -> dict[tuple[str, str], list[EffectivePackTranslation]]:
    """擋下的語系檔譯文，依（輸出檔, 來源檔）分組；直接改寫的腳本與任務檔沒有舊值問題。"""
    groups: dict[tuple[str, str], list[EffectivePackTranslation]] = defaultdict(list)
    for item in held:
        origin = item.origin
        if _is_kubejs_json_origin(origin):
            relative = f"kubejs/{_kubejs_lang_target(origin.source_path)}"
        elif origin.source_kind == KIND_FTB_QUEST_LANG:
            target = _ftb_lang_target(origin.source_path)
            relative = f"config/ftbquests/quests/{target}"
        else:
            continue
        groups[relative, origin.source_path].append(item)
    return groups


def _clear_held_values(
    pack: _PackView,
    stage: Path,
    held: list[EffectivePackTranslation],
) -> None:
    """輸出的語系檔以既有內容為基底，擋下的譯文可能早就在裡面：完全相同的換回原文。

    值不同的可能是人工改過，保留。``held`` 只能是來源檔已驗證過的條目，否則會拿
    資料庫裡過期的原文蓋掉正確的舊值。
    """
    for (relative, _source), items in _held_files(held).items():
        staged = stage / relative
        if staged.is_file():
            _clear_values(relative, _source_path(pack, items[0]), staged, items)


def _note_held_values_left(
    pack: _PackView,
    stage: Path,
    held: list[EffectivePackTranslation],
    report: PackOutputReport,
    progress: Callable[[str], None] | None,
) -> None:
    """列出發布後遊戲仍會顯示的錯譯：檔案這次沒有輸出，模組包維持現狀。"""
    for (relative, _source), items in _held_files(held).items():
        final = stage / relative
        if not final.is_file():
            final = pack.root / relative
        if not final.is_file():
            continue
        try:
            with tempfile.TemporaryDirectory(prefix="pack-output-held-") as temp:
                trial = Path(temp) / final.name  # 只在暫存複本上比對
                shutil.copy2(final, trial)
                left = _clear_values(
                    relative, _source_path(pack, items[0]), trial, items
                )
        except (PackOutputError, OSError, ValueError):
            # 這次沒有輸出的檔案讀不懂，不影響其他檔案發布
            report.held_back_left.append(f"{relative}（檔案無法讀取，未能確認）")
            continue
        report.held_back_left.extend(f"{relative}:{key}" for key in left)
    if report.held_back_left:
        _note(
            progress,
            f"⚠️ 其中 {len(report.held_back_left):,} 筆錯的舊譯文可能還在語系檔裡"
            "（這次沒有輸出那個檔案），遊戲仍會顯示："
            + "、".join(report.held_back_left[:5]),
        )


def _clear_values(
    relative: str, source: Path, path: Path, items: list[EffectivePackTranslation]
) -> list[str]:
    if relative.startswith("kubejs/"):
        return _clear_json_values(path, items)
    return _clear_ftb_values(source, path, items)


def _clear_json_values(path: Path, items: list[EffectivePackTranslation]) -> list[str]:
    """拿掉語系 JSON 裡與擋下的譯文相同的鍵，遊戲改顯示原文；回傳改動的鍵。"""
    values = _read_json_object(path)
    cleared = [
        key for item in items if values.get(key := _lang_key(item.key)) == item.zh_tw
    ]
    for key in cleared:
        values.pop(key, None)
    if cleared:
        path.write_text(
            json.dumps(values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return cleared


def _clear_ftb_values(
    source: Path, path: Path, items: list[EffectivePackTranslation]
) -> list[str]:
    """把任務語系檔裡與擋下的譯文相同的值換回原文；回傳改動的鍵。"""
    keys = {
        key: item
        for item in items
        if (key := _ftb_lang_update_key(item.origin.selector)) is not None
    }
    with tempfile.TemporaryDirectory(prefix="pack-output-probe-") as temp:
        probe = Path(temp) / path.name
        shutil.copy2(path, probe)
        _changed, _candidates, details = patch_lang_snbt_file(
            str(source),
            str(probe),
            {key: _plan_value(item) for key, item in keys.items()},
            return_details=True,
        )
    cleared = list(details["unchanged_keys"])
    if cleared:
        patch_lang_snbt_file(
            str(source), str(path), {key: keys[key].en_us for key in cleared}
        )
    return cleared


def _make_plan(
    pack: _PackView,
    items: list[EffectivePackTranslation],
    report: PackOutputReport,
) -> list[_PlannedTranslation]:
    plans: list[_PlannedTranslation] = []
    seen: dict[tuple[str, str], str] = {}
    for item in items:
        if not item.zh_tw.strip() or item.zh_tw == item.en_us:
            continue
        # KubeJS 的 effective translation 會同時帶入同一 entry 的來源／
        # 翻譯 origins。一般情況下只由 en_us selector 產生計畫，避免把
        # 既有語系當成新的來源事件；但沒有 en_us 的模組包會把選出的
        # zh_cn／zh_tw selector 提升為資料庫原文，此時 source_locale 會
        # 與 selector locale 相同，必須保留它作為可輸出的來源。
        if _is_kubejs_js_origin(item.origin):
            selector_locale = _kubejs_lang_locale(item.origin.selector)
            source_locale = normalize_source_locale(item.origin.source_locale or "")
            if selector_locale not in {None, "en_us"} and (
                not source_locale or source_locale != selector_locale
            ):
                continue
        target = _target_for(item)
        if target is None:
            report.unsupported.append(
                f"entry={item.entry_id} kind={item.kind} source={item.origin.source_path}"
            )
            continue
        key = (target.casefold(), _target_selector(item))
        previous = seen.get(key)
        value = _plan_value(item)
        if previous is not None and previous != value:
            report.conflicts.append(f"目標碰撞：{target} [{_target_selector(item)}]")
            continue
        seen[key] = value
        plans.append(_PlannedTranslation(item, target, value))
    return plans


def _confirm_provided_keys(
    pack: _PackView,
    matched: dict[tuple[str, str], ModTranslation],
    report: PackOutputReport,
    resource_pack: Path | None,
) -> set[tuple[str, str]]:
    """回傳遊戲確實會從資源包或模組 jar 載入譯文的鍵，並記錄它們所依賴的內容。"""
    try:
        provided = provided_lang_values(
            pack.root,
            {_kubejs_namespace(target) for target, _key in matched},
            resource_pack,
        )
    except (OSError, ValueError) as exc:
        raise PackOutputError(f"無法讀取要一起部署的資源包：{exc}") from exc
    dropped = {
        (target, key)
        for (target, key), translation in matched.items()
        if provides_translation(
            provided.get((_kubejs_namespace(target), key)), translation
        )
    }
    namespaces = {_kubejs_namespace(target) for target, _key in dropped}
    report.provided_namespaces = sorted(namespaces)
    report.provided_sha256 = provided_digest(provided, namespaces)
    return dropped


def _drop_mod_provided(
    db: TranslationDB,
    pack: _PackView,
    version: str,
    plans: list[_PlannedTranslation],
    report: PackOutputReport,
    progress: Callable[[str], None] | None,
    *,
    allow_partial: bool = False,
    resource_pack: Path | None = None,
) -> list[_PlannedTranslation]:
    """處理外語來源、而模組本身已有繁中的 KubeJS 語系 JSON 計畫（見 ``mod_provided``）。

    確認資源包或模組 jar 真的提供該鍵的譯文才拿掉；資料庫有譯文但沒有檔案提供時，
    拿掉會讓玩家看到英文，所以改寫入模組譯文。

    只決定本工具要不要寫入某個鍵；沒有部署紀錄的既有 ``zh_tw.json`` 內容不刪除，
    所以沿用進輸出的鍵另外計數並提示。
    """
    candidates = [
        plan
        for plan in plans
        if _is_kubejs_json_origin(plan.item.origin)
        and is_foreign_source(plan.item.origin.source_locale)
    ]
    if not candidates:
        return plans
    translations = mod_translations(
        db, version, (_namespace(plan.item) for plan in candidates)
    )
    # 目標鍵 → 模組譯文；同一個目標鍵可能還有其他來源（例如模組包自己的 zh_cn）產生的計畫，
    # 後面一併套用同一個結論。
    matched = {
        (plan.target, plan.item.key): translation
        for plan in candidates
        if (translation := translations.get((_namespace(plan.item), plan.item.key)))
    }
    if not matched:
        return plans
    dropped = _confirm_provided_keys(pack, matched, report, resource_pack)
    kept: list[_PlannedTranslation] = []
    unconfirmed: set[tuple[str, str]] = set()
    for plan in plans:
        target_key = (plan.target, plan.item.key)
        translation = (
            matched.get(target_key)
            if _is_kubejs_json_origin(plan.item.origin)
            else None
        )
        if translation is None:
            kept.append(plan)
        elif target_key not in dropped:
            unconfirmed.add(target_key)
            if db.is_untrusted_conflict(
                _kubejs_namespace(plan.target),
                translation.source,
                translation.review_status,
                translation.en_us,
                translation.zh_tw,
            ):
                kept.append(plan)  # 模組譯文與原文衝突，不拿它取代已通過檢查的計畫
            else:
                kept.append(_with_mod_translation(plan, translation))
    report.mod_provided_skipped = len(dropped)
    report.mod_provided_unconfirmed = len(unconfirmed)
    if unconfirmed:
        _note(
            progress,
            f"ℹ️ {len(unconfirmed):,} 個鍵在資料庫有模組繁中，但資源包與模組 jar 都沒有提供，"
            "改由 overlay 寫入",
        )
    if not dropped:
        return kept
    _note(progress, f"⏭️ 模組已有繁中，不覆蓋：{len(dropped):,} 個鍵（外語來源）")
    # 部分輸出時，會寫入的檔案讀不到只影響該組，交給逐組試寫略過
    written = set() if allow_partial else {plan.target for plan in kept}
    _count_retained(pack, dropped, written, report)
    if report.mod_provided_retained:
        _note(
            progress,
            f"⚠️ 來源模組包既有的 zh_tw.json 仍有其中 "
            f"{report.mod_provided_retained:,} 個鍵，沒有部署紀錄可確認是本工具寫入的，"
            "不會刪除，遊戲內仍會覆蓋模組繁中；"
            "若那些是先前部署的輸出，請先從模組包刪除再重新產出",
        )
    if report.mod_provided_unchecked:
        _note(
            progress,
            f"⚠️ {len(report.mod_provided_unchecked):,} 個既有 zh_tw.json 無法讀取，"
            "是否仍有會覆蓋模組繁中的舊鍵未知，請自行檢查："
            + ", ".join(report.mod_provided_unchecked[:5]),
        )
    return kept


def _with_mod_translation(
    plan: _PlannedTranslation, translation: ModTranslation
) -> _PlannedTranslation:
    """改用模組條目的原文與譯文；譯文通不過格式檢查時維持原計畫，避免拖累整個檔案。"""
    english = translation.en_us or plan.item.en_us
    if analyze_format_diagnostics(
        english, translation.zh_tw, kind=plan.item.kind
    ).has_issues:
        return plan
    item = replace(plan.item, en_us=english, zh_tw=translation.zh_tw)
    return replace(plan, item=item, value=translation.zh_tw)


def _kubejs_namespace(target: str) -> str:
    """``assets/<namespace>/lang/zh_tw.json`` 的 namespace。"""
    return target.split("/")[1]


def _is_manual_edit(pack: _PackView, plan: _PlannedTranslation) -> bool:
    """計畫要寫入的位置在部署後是否被手動修改過。"""
    origin = plan.item.origin
    if _is_kubejs_json_origin(origin):
        source = pack.restored.get(plan.target)
        return source is not None and _lang_key(plan.item.key) in source.manual_keys
    if origin.source_kind != KIND_KUBEJS_SCRIPT and not _is_kubejs_js_origin(origin):
        return False
    source = pack.restored.get(_safe_relative(origin.source_path))
    return source is not None and source.manual_file


def _drop_manual_edits(
    pack: _PackView, plans: list[_PlannedTranslation]
) -> list[_PlannedTranslation]:
    return [plan for plan in plans if not _is_manual_edit(pack, plan)]


def _record_manual_state(
    pack: _PackView,
    report: PackOutputReport,
    progress: Callable[[str], None] | None,
) -> None:
    """依檔案現況列出手動修改與被刪除的檔案，不受本次有沒有候選譯文影響。"""
    status = managed_status(pack.managed, pack.restored)
    report.manual_kept = list(status.manual)
    report.managed_deleted = list(status.deleted)
    if report.manual_kept:
        _note(
            progress,
            f"✋ {len(report.manual_kept):,} 個鍵或腳本在部署後被手動修改，保留現況不覆蓋；"
            "語系鍵要改用資料庫譯文時，先從 zh_tw.json 刪除該鍵再輸出；腳本要重新套用時，"
            "使用 tools/deploy_overlay.py reapply；模組包更新的新版腳本要先從 "
            f"kubejs/{MANAGED_DIR}/manifest.json 刪除該檔的項目："
            + ", ".join(report.manual_kept[:5]),
        )
    if report.managed_deleted:
        _note(
            progress,
            f"ℹ️ {len(report.managed_deleted):,} 個先前部署的檔案已從模組包刪除："
            + ", ".join(report.managed_deleted[:5]),
        )


def _drop_invalid_lang_keys(
    plans: list[_PlannedTranslation], report: PackOutputReport
) -> list[_PlannedTranslation]:
    """部分輸出時，語系 JSON 只略過格式不符的鍵。

    整個檔案略過會讓先前部署的舊譯文全部留在模組包；語系檔各鍵獨立，排除單一鍵不影響其他鍵。
    """
    kept: list[_PlannedTranslation] = []
    for plan in plans:
        if _is_kubejs_json_origin(plan.item.origin):
            diagnostics = analyze_format_diagnostics(
                plan.item.en_us, plan.value, kind=plan.item.kind
            )
            if diagnostics.has_issues:
                _record_untranslated(
                    report,
                    f"kubejs/{plan.target}:{_lang_key(plan.item.key)} "
                    f"(格式驗證失敗：{'；'.join(diagnostics.summary_lines)})",
                )
                continue
        kept.append(plan)
    return kept


def _planned_kubejs_values(
    plans: list[_PlannedTranslation],
) -> dict[str, dict[str, str] | None]:
    """本次寫入的 KubeJS 檔案：語系檔是各鍵值的雜湊，腳本是 ``None``。"""
    written: dict[str, dict[str, str] | None] = {}
    for plan in plans:
        origin = plan.item.origin
        if _is_kubejs_json_origin(origin):
            keys = written.setdefault(plan.target, {})
            keys[_lang_key(plan.item.key)] = value_hash(plan.value)
        elif origin.source_kind == KIND_KUBEJS_SCRIPT or _is_kubejs_js_origin(origin):
            written[_safe_relative(origin.source_path)] = None
    return written


def _restage_managed_files(
    pack: _PackView,
    stage: Path,
    selection: tuple[list[EffectivePackTranslation], list[EffectivePackTranslation]],
    plans: list[_PlannedTranslation],
    report: PackOutputReport,
    progress: Callable[[str], None] | None,
) -> None:
    """補上「先前部署過、本次不再有譯文」的還原檔，並寫出新的部署紀錄。

    ``selection`` 是（這次考慮過的全部條目, 其中被擋下的）；部署前的原始內容
    可能就有相同的錯譯，還原後一樣要換回原文。

    只處理本次確實考慮過、且沒有被略過的目標；其他檔案不寫進輸出，模組包維持現狀，
    紀錄原樣保留，才不會因為這次少讀到資料就把既有中文清掉。
    """
    items, held = selection
    skipped = {group.target.casefold() for group in report.skipped_groups}
    considered = {
        group.removeprefix("kubejs/")
        for group in {_output_group(item) for item in items}
        if group.startswith("kubejs/") and group.casefold() not in skipped
    }
    written = _planned_kubejs_values(plans)
    managed: dict[str, ManagedFile] = {}
    for relative, entry in pack.managed.items():
        restored = pack.restored.get(relative)
        entry = _without_expired_consent(entry, restored)
        if restored is None or restored.manual_file:
            # 檔案已被刪除時也保留紀錄，之後被放回來時才認得出是本工具寫的內容
            managed[relative] = entry
            continue
        if relative not in considered or (
            restored.reapply_allowed and relative not in written
        ):
            # 已同意重新套用、但還沒有譯文的腳本：內容已是原文，紀錄留著才認得出之後的修改
            managed[relative] = entry
            report.managed_untouched.append(f"kubejs/{relative}")
            continue
        report.managed_removed += _count_removed_keys(
            pack, relative, entry, written.get(relative) or {}
        )
        if relative not in written:
            staged = stage / "kubejs" / relative
            _stage_restored_file(staged, restored)
            _clear_held_values(
                pack,
                stage,
                [item for item in held if _target_for(item) == relative],
            )
            if restored.manual_keys:
                managed[relative] = ManagedFile(
                    content_hash(staged.read_bytes()),
                    entry.original,
                    _remembered_keys(entry, restored),
                )
    for relative, keys in written.items():
        output = (stage / "kubejs" / relative).read_bytes()
        original = _original_content(pack, relative, is_script=keys is None)
        if keys is not None and relative in pack.restored:
            remembered = _remembered_keys(
                pack.managed[relative], pack.restored[relative]
            )
            keys = {**remembered, **keys}
        managed[relative] = ManagedFile(content_hash(output), original, keys)
    _note_managed_changes(report, progress)
    if managed or pack.managed:
        # 沒有剩餘項目時也要寫出空的紀錄，取代模組包裡的舊紀錄
        write_managed_files(stage / "kubejs", managed)


def _note_managed_changes(
    report: PackOutputReport, progress: Callable[[str], None] | None
) -> None:
    if report.managed_removed:
        _note(
            progress,
            f"🧹 移除先前部署、本次不再提供的舊譯文：{report.managed_removed:,} 個鍵",
        )
    if report.managed_untouched:
        _note(
            progress,
            f"ℹ️ {len(report.managed_untouched):,} 個先前部署的檔案本次沒有可輸出的內容，"
            "維持模組包現狀：" + ", ".join(report.managed_untouched[:5]),
        )


def _stage_restored_file(path: Path, restored: RestoredFile) -> None:
    """把還原後的來源內容放進輸出；來源原本沒有的語系檔以空物件代表。"""
    content = b"{}\n" if restored.content is None else restored.content
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _without_expired_consent(
    entry: ManagedFile, restored: RestoredFile | None
) -> ManagedFile:
    """檔案消失或已不是使用者同意的那一版：同意到此為止，之後換回去也要重新確認。"""
    if restored is not None and restored.reapply_allowed:
        return entry
    return replace(entry, reapply=None)


def _remembered_keys(entry: ManagedFile, restored: RestoredFile) -> dict[str, str]:
    """手動修改的鍵沿用舊雜湊；少了它，換回原文的鍵下次會被當成沒有部署過。"""
    keys = entry.keys or {}
    return {key: keys[key] for key in restored.manual_keys if key in keys}


def _count_removed_keys(
    pack: _PackView, relative: str, entry: ManagedFile, written: dict[str, str]
) -> int:
    """模組包現有、由本工具寫入且本次不再寫入的鍵數（手動改過的不算）。"""
    if entry.keys is None:
        return 0
    current = _read_json_object(pack.root / "kubejs" / relative)
    return sum(
        entry.keys.get(key) == value_hash(value) and key not in written
        for key, value in current.items()
    )


def _original_content(
    pack: _PackView, relative: str, *, is_script: bool
) -> bytes | None:
    """本工具第一次寫入前的來源內容。

    語系檔的手動修改逐鍵辨識，不併入原始檔，下次才仍認得出來；腳本無法逐段辨識，
    以這次實際使用的來源為準。
    """
    previous = pack.managed.get(relative)
    if previous is not None and not is_script:
        return previous.original
    source = pack.kubejs_file(relative)
    return source.read_bytes() if source.is_file() else None


def _count_retained(
    pack: _PackView,
    dropped: set[tuple[str, str]],
    written: set[str],
    report: PackOutputReport,
) -> None:
    """計算被排除的鍵有多少仍在來源模組包既有的 ``zh_tw.json``。

    沒有任何計畫的目標檔不會出現在輸出，模組包裡的舊檔仍在遊戲中生效，所以一併計入。
    這些不寫入的檔案只用於提示，讀取失敗不阻擋發布，改記在 ``mod_provided_unchecked``；
    會寫入的檔案讀取失敗則照常拒絕。
    """
    keys_by_target: dict[str, set[str]] = defaultdict(set)
    for target, key in dropped:
        keys_by_target[target].add(key)
    for target, keys in keys_by_target.items():
        try:
            path = pack.kubejs_file(target)
            existing = _read_json_object(path) if path.is_file() else {}
        except (OSError, PackOutputError):
            if target in written:
                raise
            report.mod_provided_unchecked.append(f"kubejs/{target}")
            continue
        report.mod_provided_retained += len(keys & existing.keys())


def _namespace(item: EffectivePackTranslation) -> str:
    return content_mod_value(item.kind, item.mod_id)


def _plan_value(item: EffectivePackTranslation) -> str:
    """FTB 多行文字以換行字元分行；LM 偶爾回傳 CRLF，寫回後重掃描會多出一個空行。

    輸出前統一成 LF，寫入值與重掃描讀回的值才會一致。
    """
    if item.kind in _FTB_KINDS or item.origin.source_kind in _FTB_KINDS:
        return item.zh_tw.replace("\r\n", "\n").replace("\r", "\n")
    return item.zh_tw


def _target_for(item: EffectivePackTranslation) -> str | None:
    origin = item.origin
    if origin.source_kind == KIND_KUBEJS_SCRIPT:
        return f"kubejs-script/{origin.source_path}"
    if _is_kubejs_js_origin(origin):
        return f"kubejs-script/{origin.source_path}"
    if _is_kubejs_json_origin(origin):
        return _kubejs_lang_target(origin.source_path)
    if origin.source_kind == KIND_FTB_QUESTS:
        return f"ftb-quest/{origin.source_path}"
    if origin.source_kind == KIND_FTB_QUEST_LANG:
        return f"ftb-lang/{origin.source_path}"
    return None


def overlay_target_path(
    kind: str, source_path: str, *, format_profile: str = ""
) -> str | None:
    """回傳來源條目在模組包 overlay 中的相對目標路徑。

    這是 manifest 與輸出契約共用的唯一路徑映射；不把 KubeJS／FTB 內容
    假裝成 Resource Pack，也不讓報告自行複製另一套路徑規則。
    """
    relative = _safe_relative(source_path)
    if kind == KIND_KUBEJS_SCRIPT or (
        kind == KIND_KUBEJS_LANG and format_profile == "kubejs-js"
    ):
        return f"kubejs/{relative}"
    if kind == KIND_KUBEJS_LANG:
        return f"kubejs/{_kubejs_lang_target(relative)}"
    if kind == KIND_FTB_QUESTS:
        return f"config/ftbquests/quests/{relative}"
    if kind == KIND_FTB_QUEST_LANG:
        return f"config/ftbquests/quests/{_ftb_lang_target(relative)}"
    return None


def _target_selector(item: EffectivePackTranslation) -> str:
    origin = item.origin
    if _is_kubejs_json_origin(origin):
        return _lang_key(item.key)
    if _is_kubejs_js_origin(origin):
        # selector 包含 locale、namespace 與 occurrence；writer 必須使用
        # 同一個 selector，不能只用 key 對整個 JS 做模糊替換。
        return f"{origin.source_path}|{origin.selector}"
    return item.key


def _is_kubejs_lang_origin(origin) -> bool:
    """判斷 KubeJS 語系來源，並相容 PR #220 早期寫入的 ``lang`` rows。"""
    return origin.source_kind in _KUBEJS_LANG_KINDS and origin.format_profile in {
        "lang-json",
        "kubejs-js",
    }


def _is_kubejs_json_origin(origin) -> bool:
    return _is_kubejs_lang_origin(origin) and origin.format_profile == "lang-json"


def _is_kubejs_js_origin(origin) -> bool:
    return _is_kubejs_lang_origin(origin) and origin.format_profile == "kubejs-js"


def _kubejs_lang_locale(selector: str) -> str | None:
    match = _KUBEJS_LANG_SELECTOR.match(selector)
    return match.group("locale").lower() if match else None


def _plan_sources(
    pack: _PackView, plans: list[_PlannedTranslation]
) -> dict[Path, set[str]]:
    """每個來源檔只解析一次路徑，並收集計畫引用的來源 hash。

    ``_source_path`` 會逐層檢查 reparse point 並 ``resolve``，成本不低；十幾萬筆
    計畫其實只對應幾百個檔案，所以以 (種類, 相對路徑) 去重後再解析。
    """
    resolved: dict[tuple[str, str], Path] = {}
    hashes: dict[Path, set[str]] = defaultdict(set)
    for plan in plans:
        origin = plan.item.origin
        key = (origin.source_kind, origin.source_path)
        source = resolved.get(key)
        if source is None:
            source = resolved[key] = _source_path(pack, plan.item)
        hashes[source].add(origin.source_hash)
    return hashes


def _validate_sources(
    pack: _PackView,
    plans: list[_PlannedTranslation],
    report: PackOutputReport,
) -> None:
    expected_by_source = _plan_sources(pack, plans)
    for source in expected_by_source:
        report.source_files_checked += 1
        if not source.is_file():
            report.stale_sources.append(str(pack.shown(source)))
            continue
        if not _source_path_is_safe(pack.base_of(source), source):
            report.stale_sources.append(
                f"{pack.shown(source)} (symbolic link 或 junction)"
            )

    for source, expected_hashes in expected_by_source.items():
        if not expected_hashes or "" in expected_hashes:
            report.stale_sources.append(f"{pack.shown(source)} (缺少來源 hash)")
            continue
        if len(expected_hashes) > 1:
            report.conflicts.append(
                f"來源 hash 不一致：{pack.shown(source)} ({len(expected_hashes)} 個版本)"
            )
            continue
        if not source.is_file():
            # 來源不存在已在第一輪加入 stale；不要再次重複列出。
            if str(pack.shown(source)) not in report.stale_sources:
                report.stale_sources.append(str(pack.shown(source)))
            continue
        expected = next(iter(expected_hashes))
        if (
            _sha256(source) != expected
            and str(pack.shown(source)) not in report.stale_sources
        ):
            report.stale_sources.append(str(pack.shown(source)))


def _write_plan(
    pack: _PackView,
    stage: Path,
    plans: list[_PlannedTranslation],
    report: PackOutputReport,
) -> int:
    kubejs_maps: dict[str, dict[str, str]] = defaultdict(dict)
    lang_updates: dict[str, dict[str, str]] = defaultdict(dict)
    quest_updates: dict[str, dict[str, str]] = defaultdict(dict)
    ftb_lang_updates: dict[str, dict[str, str]] = defaultdict(dict)

    for plan in plans:
        item = plan.item
        origin = item.origin
        if origin.source_kind == KIND_KUBEJS_SCRIPT or _is_kubejs_js_origin(origin):
            key = _target_selector(item)
            kubejs_maps[origin.source_path][key] = plan.value
        elif _is_kubejs_json_origin(origin):
            lang_updates[plan.target][_lang_key(item.key)] = plan.value
        elif origin.source_kind == KIND_FTB_QUESTS:
            update_key = _quest_update_key(item)
            if update_key is not None:
                quest_updates[origin.source_path][update_key] = plan.value
            else:
                report.unapplied.append(
                    f"{origin.source_path}:{item.key} (無法建立 quest selector)"
                )
        elif origin.source_kind == KIND_FTB_QUEST_LANG:
            update_key = _ftb_lang_update_key(origin.selector)
            if update_key is not None:
                ftb_lang_updates[origin.source_path][update_key] = plan.value
            else:
                report.unapplied.append(
                    f"{origin.source_path}:{item.key} (無法建立 lang selector)"
                )

    applied = 0
    # 部署過的腳本要從還原後的原始檔重新產生，與其他腳本分開注入
    scripts_by_root: dict[Path, dict[str, dict[str, str]]] = defaultdict(dict)
    for source_path, values in kubejs_maps.items():
        base = pack.base_of(pack.kubejs_file(source_path))
        scripts_by_root[base][source_path] = values
    for base, scripts in scripts_by_root.items():
        with tempfile.TemporaryDirectory(prefix="pack-output-kubejs-") as temp:
            translated = Path(temp)
            for source_path, values in scripts.items():
                target = translated / Path(source_path).with_suffix(".json")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    json.dumps(values, ensure_ascii=False), encoding="utf-8"
                )
            result = inject(
                str(base / "kubejs"),
                str(translated),
                str(stage / "kubejs"),
            )
            applied_keys = set(result.get("applied_translation_keys", ()))
            for source_path, values in scripts.items():
                expected = set(values)
                matched = expected & applied_keys
                report.entries_verified += len(matched)
                applied += len(matched)
                for key in sorted(expected - matched):
                    report.unapplied.append(
                        f"{source_path}:{key} (KubeJS selector 未命中)"
                    )

    applied += _write_kubejs_lang_updates(pack, stage, lang_updates, report)

    quests_root = pack.root / "config" / "ftbquests" / "quests"
    for source_path, updates in quest_updates.items():
        src = safe_pack_path(quests_root, source_path)
        dst = stage / "config" / "ftbquests" / "quests" / _safe_relative(source_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        _changed, _candidates, details = patch_quest_snbt_file(
            str(src), str(dst), updates, return_details=True
        )
        matched = set(details["changed_keys"]) | set(details["unchanged_keys"])
        report.entries_verified += len(matched)
        applied += len(details["changed_keys"])
        for key in sorted(set(updates) - matched):
            report.unapplied.append(
                f"{source_path}:{key} (quest selector 未命中或型別不符)"
            )

    # 多個來源語系檔（en_us 與只有部分 key 的其他語系）會對應到同一個 zh_tw 目標檔。
    # 目標檔只能以基底建立一次，之後每個來源只在其上補丁；若每個來源都重新複製基底，
    # 後處理的來源會把先前已寫入的譯文整個蓋掉。
    prepared_targets: set[str] = set()
    for source_path, updates in ftb_lang_updates.items():
        src = safe_pack_path(quests_root, source_path)
        target_path = _ftb_lang_target(source_path)
        dst = stage / "config" / "ftbquests" / "quests" / target_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        if target_path not in prepared_targets:
            prepared_targets.add(target_path)
            _prepare_ftb_lang_target(quests_root, target_path, src, dst)
        _changed, _candidates, details = patch_lang_snbt_file(
            str(src), str(dst), updates, return_details=True
        )
        matched = set(details["changed_keys"]) | set(details["unchanged_keys"])
        report.entries_verified += len(matched)
        applied += len(details["changed_keys"])
        for key in sorted(set(updates) - matched):
            report.unapplied.append(
                f"{source_path}:{key} (lang selector 未命中或型別不符)"
            )
    return applied


def _write_kubejs_lang_updates(
    pack: _PackView,
    stage: Path,
    lang_updates: dict[str, dict[str, str]],
    report: PackOutputReport,
) -> int:
    """以來源既有 zh_tw JSON 為基底寫入本次已驗證的 KubeJS 鍵。"""
    applied = 0
    for relative_target, values in lang_updates.items():
        destination = stage / "kubejs" / relative_target
        destination.parent.mkdir(parents=True, exist_ok=True)
        existing_target = pack.kubejs_file(relative_target)
        merged_values: dict[str, Any] = {}
        if existing_target.exists():
            if not existing_target.is_file():
                raise PackOutputError(f"KubeJS lang 目標不是檔案：{existing_target}")
            merged_values = _read_json_object(existing_target)
        merged_values.update(values)
        destination.write_text(
            json.dumps(merged_values, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        applied += len(values)
        report.entries_verified += len(values)
    return applied


def _source_path(pack: _PackView, item: EffectivePackTranslation) -> Path:
    origin = item.origin
    if (
        origin.source_kind == KIND_FTB_QUESTS
        or origin.source_kind == KIND_FTB_QUEST_LANG
    ):
        return safe_pack_path(
            pack.root / "config" / "ftbquests" / "quests", origin.source_path
        )
    return pack.kubejs_file(origin.source_path)


def _safe_relative(value: str) -> str:
    raw = value.replace("\\", "/")
    path = PurePosixPath(raw)
    if (
        path.is_absolute()
        or ".." in path.parts
        or not raw
        or raw.endswith("/")
        or "\x00" in raw
        or (path.parts and ":" in path.parts[0])
    ):
        raise PackOutputError(f"非法來源相對路徑：{value}")
    return path.as_posix()


def safe_pack_path(root: Path, value: str) -> Path:
    """把相對路徑接到根目錄；越界、非法路徑或經過連結時拒絕。"""
    relative = Path(_safe_relative(value))
    _reject_reparse_components(root, relative)
    resolved = (root / relative).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise PackOutputError(f"來源路徑越界：{value}") from exc
    return resolved


def _reject_reparse_components(root: Path, relative: Path) -> None:
    """拒絕來源路徑中的 symlink、junction 或 Windows reparse point。"""
    current = root
    for part in relative.parts:
        current /= part
        if _is_reparse_point(current):
            raise PackOutputError(
                f"來源路徑包含 symlink/junction/reparse point：{current}"
            )


def _is_reparse_point(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction) and is_junction():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    return bool(is_junction and is_junction(path))


def _source_path_is_safe(pack_root: Path, source: Path) -> bool:
    """確認來源檔案與其父層沒有把輸出導向模組包外的 reparse point。"""
    try:
        relative = source.resolve().relative_to(pack_root.resolve())
    except ValueError:
        return False
    current = pack_root.resolve()
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return False
        if _is_reparse_point(current):
            return False
    return True


def _verify_stage_with_rescan(
    pack: _PackView,
    stage: Path,
    version: str,
    plans: list[_PlannedTranslation],
    report: PackOutputReport,
    *,
    allow_partial: bool = False,
) -> None:
    """在發布前以同一掃描器重讀 stage，避免只相信 writer 的計數。

    ``allow_partial`` 時，來源檔原本就有的不支援欄位只列入 ``untranslated_fields``；
    寫入後才出現的問題仍視為失敗。
    """
    if not plans:
        return
    _validate_stage_files(stage, report)
    if report.unapplied:
        return
    with tempfile.TemporaryDirectory(prefix="pack-output-rescan-") as temp:
        verification_root = Path(temp)
        _copy_plan_sources(pack, verification_root, plans)
        source_issues = (
            _untranslated_issue_ids(scan_pack_sources(verification_root, version))
            if allow_partial
            else frozenset()
        )
        _copy_stage_files(stage, verification_root)
        result = scan_pack_sources(verification_root, version)
        report.entries_reparsed = len(result.items)
        for issue in result.issues:
            reason = issue.get("reason", "unknown")
            if reason in _RECOVERED_ISSUES:
                # 掃描器已明確容錯來源結尾多餘的括號，輸出的檔案仍會經過嚴格驗證；
                # 這是來源的警告，不是覆蓋層套用失敗。
                continue
            source = issue.get("source_path") or issue.get("source_archive") or "來源"
            if _issue_id(issue) in source_issues:
                _record_untranslated(
                    report, _untranslated_text(issue, verification_root)
                )
                continue
            report.unapplied.append(f"重掃描問題：{source} ({reason})")
        _check_rescan_identity(plans, result, report)


def _issue_id(issue: dict[str, str]) -> tuple[str, str, str]:
    return (
        issue.get("source_archive", ""),
        issue.get("reason", ""),
        issue.get("detail", ""),
    )


def _untranslated_issue_ids(
    result: PackScanResult,
) -> frozenset[tuple[str, str, str, str]]:
    return frozenset(
        _issue_id(issue)
        for issue in result.issues
        if issue.get("reason") in _UNTRANSLATED_SOURCE_REASONS
    )


def _copy_plan_sources(
    pack: _PackView, verification_root: Path, plans: list[_PlannedTranslation]
) -> None:
    for source in _plan_sources(pack, plans):
        relative = source.relative_to(pack.base_of(source))
        destination = verification_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def _copy_stage_files(stage: Path, verification_root: Path) -> None:
    for path in stage.rglob("*"):
        if not path.is_file() or path.name == OUTPUT_OWNERSHIP_MARKER:
            continue
        relative = path.relative_to(stage)
        destination = verification_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)


def _validate_stage_files(stage: Path, report: PackOutputReport) -> None:
    for path in stage.rglob("*"):
        if not path.is_file() or path.name == OUTPUT_OWNERSHIP_MARKER:
            continue
        try:
            if path.suffix.lower() == JSON5_SUFFIX:
                read_json5_lang(path)
            elif path.suffix.lower() == ".json":
                value = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    report.unapplied.append(f"{path} (JSON 根節點不是 object)")
            elif path.suffix.lower() == ".snbt" and walk_snbt_file(str(path)) is None:
                report.unapplied.append(f"{path} (SNBT 無法重新解析)")
            elif path.suffix.lower() == ".js":
                _validate_javascript_file(path, report)
        except (OSError, UnicodeError, ValueError) as exc:
            report.unapplied.append(f"{path} (輸出格式驗證失敗：{exc})")


def _validate_javascript_file(path: Path, report: PackOutputReport) -> None:
    """用 Node 的 parser 驗證完整輸出腳本，而不把 UTF-8 可讀誤當成語法正確。"""
    node = shutil.which("node")
    if not node:
        report.unapplied.append(f"{path} (JS 語法驗證失敗：找不到 node)")
        return
    try:
        result = subprocess.run(
            [node, "--check", str(path)],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        report.unapplied.append(f"{path} (JS 語法驗證失敗：{exc})")
        return
    if result.returncode:
        detail = (result.stderr or result.stdout or "語法錯誤").strip()
        report.unapplied.append(f"{path} (JS 語法驗證失敗：{detail})")


def _check_rescan_identity(
    plans: list[_PlannedTranslation], result: PackScanResult, report: PackOutputReport
) -> None:
    """以 kind/path/selector/key 對齊掃描結果，不以連續 ordinal 猜測。"""
    index = _build_rescan_index(result)
    for plan in plans:
        candidates = _find_rescanned_items(plan, index)
        if not candidates:
            report.unapplied.append(
                f"{plan.item.origin.source_path}:{plan.item.origin.selector} (重掃描未找到)"
            )
            continue
        values = {item.zh_tw or item.en_us for item in candidates}
        if len(values) > 1:
            report.conflicts.append(
                f"重掃描 identity 碰撞：{plan.item.origin.source_path}:"
                f"{plan.item.origin.selector} ({len(candidates)} 筆不同內容)"
            )
            continue
        item = next(
            (
                candidate
                for candidate in candidates
                if (candidate.zh_tw or candidate.en_us) == plan.value
            ),
            candidates[0],
        )
        diagnostics = analyze_format_diagnostics(
            plan.item.en_us, plan.value, kind=plan.item.kind
        )
        if diagnostics.has_issues:
            report.unapplied.append(
                f"{plan.item.origin.source_path}:{plan.item.origin.selector} "
                f"(格式驗證失敗：{'；'.join(diagnostics.summary_lines)})"
            )
            continue
        value = item.zh_tw or item.en_us
        if value != plan.value:
            report.unapplied.append(
                f"{plan.item.origin.source_path}:{plan.item.origin.selector} (重掃描內容不一致)"
            )
            continue
        report.entries_rescan_verified += 1


def _build_rescan_index(
    result: PackScanResult,
) -> dict[tuple[str, str, str], list[Any]]:
    """一次建立重掃描 identity index，避免每個計畫反覆線性掃描結果。"""
    index: dict[tuple[str, str, str], list[Any]] = defaultdict(list)
    for item in result.items:
        exact_key = (item.kind, item.source_path, item.source_selector)
        index[exact_key].append(item)
        if (
            item.kind in _KUBEJS_LANG_KINDS
            and "ClientEvents.lang[" in item.source_selector
        ):
            index[
                (
                    item.kind,
                    item.source_path,
                    _kubejs_normalized_selector(item.source_selector),
                )
            ].append(item)
    return index


def _find_rescanned_items(
    plan: _PlannedTranslation,
    index: dict[tuple[str, str, str], list[Any]],
) -> list[Any]:
    origin = plan.item.origin
    if _is_kubejs_json_origin(origin):
        target_path = plan.target
        key = _lang_key(plan.item.key)
        return index.get((KIND_KUBEJS_LANG, target_path, f"lang:zh_tw:{key}"), [])
    if _is_kubejs_js_origin(origin):
        selector = _kubejs_emitted_selector(origin.selector)
        candidates: list[Any] = []
        for kind in (KIND_KUBEJS_LANG, KIND_LANG):
            candidates.extend(
                index.get((kind, origin.source_path, selector), [])
                or index.get(
                    (
                        kind,
                        origin.source_path,
                        _kubejs_normalized_selector(selector),
                    ),
                    [],
                )
            )
        target_locale = _kubejs_lang_locale(selector)
        if target_locale is not None:
            localized = [
                item
                for item in candidates
                if _kubejs_lang_locale(item.source_selector) == target_locale
            ]
            if localized:
                candidates = localized
        # 先保留完整候選集合，讓呼叫端檢查 normalized selector 是否把
        # 不同 occurrence／不同內容錯誤合併。不能用預期譯文反向篩掉
        # 候選，否則真正的 identity collision 會被看成成功重掃描。
        return candidates
    target_path = origin.source_path
    kind = origin.source_kind
    if origin.source_kind in {KIND_FTB_QUEST_LANG, KIND_FTB_QUESTS}:
        target_path = target_path.removeprefix("config/ftbquests/quests/")
    exact = index.get((kind, target_path, origin.selector), [])
    if exact or kind != KIND_FTB_QUEST_LANG:
        return exact
    migrated = _ftb_lang_current_selector(origin.selector, origin.source_path)
    return index.get((kind, target_path, migrated), []) if migrated else []


def _ftb_lang_current_selector(selector: str, source_path: str) -> str | None:
    """舊版 FTB 語系 selector（``lang:<key>``）在新版掃描中的對應 selector。

    只在來源檔案路徑明確帶有 locale（``lang/<locale>.snbt``、``lang/<locale>/…``）時才對應；
    沒有證據就回傳 ``None``，不猜測。已經是新版格式的 selector 不需要對應。
    """
    if not selector.startswith("lang:"):
        return None
    value = selector[5:]
    head = value.split(":", 1)[0]
    if ":" in value and normalize_source_locale(head) is not None:
        return None
    locale = locale_from_source_path(source_path)
    return f"lang:{locale}:{value}" if locale is not None else None


def _kubejs_emitted_selector(selector: str) -> str:
    """把來源 ClientEvents.lang identity 對應到 writer 產生的 zh_tw identity。"""
    match = _KUBEJS_LANG_SELECTOR.match(selector)
    if match is None or match.group("locale").lower() == "zh_tw":
        return selector
    return re.sub(
        r"ClientEvents\.lang\[[^\]]+\]",
        "ClientEvents.lang[zh_tw]",
        selector,
        count=1,
    )


def _kubejs_normalized_selector(selector: str) -> str:
    """忽略輸出追加區塊重新編號的 locale occurrence。"""
    normalized = re.sub(
        r"ClientEvents\.lang\[[^\]]+\]",
        "ClientEvents.lang[zh_tw]",
        selector,
        count=1,
    )
    return re.sub(r"(\.event\.add\[)\d+(\])", r"\1*\2", normalized, count=1)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _kubejs_lang_target(source_path: str) -> str:
    relative = _safe_relative(source_path)
    parts = list(PurePosixPath(relative).parts)
    if len(parts) < 3 or parts[-2].lower() != "lang":
        raise PackOutputError(
            f"KubeJS lang 來源路徑不符合 assets/<namespace>/lang：{source_path}"
        )
    parts[-1] = "zh_tw.json"
    return "/".join(parts)


def _lang_key(key: str) -> str:
    return key


def _quest_update_key(item: EffectivePackTranslation) -> str | None:
    id_match = _QUEST_ID.search(item.key)
    field_match = _QUEST_FIELD.search(item.origin.selector)
    if id_match is None or field_match is None:
        return None
    return f"id:{id_match.group(1)}|{field_match.group(1)}"


def _ftb_lang_update_key(selector: str) -> str | None:
    if not selector.startswith("lang:"):
        return None
    value = selector[5:]
    parts = value.split(":", 1)
    if len(parts) == 2 and normalize_source_locale(parts[0]) is not None:
        return parts[1]
    # 舊版資料庫的 FTB selector 沒有 locale；保留讀取相容性。
    return value


def _prepare_ftb_lang_target(
    quests_root: Path, target_path: str, src: Path, dst: Path
) -> None:
    """建立 zh_tw 目標檔的初始內容，之後只覆蓋明確命中的 selector。

    既有 zh_tw 檔案可能含有沒有進入本次 ModDB 計畫的鍵；若一律由 en_us 建立 stage，
    部署 overlay 時會靜默刪掉那些既有內容。
    """
    shutil.copy2(_ftb_lang_base(quests_root, target_path, src), dst)
    english = _ftb_lang_english(quests_root, target_path)
    if dst.suffix.lower() != JSON5_SUFFIX or english is None:
        return
    # 讀不出來的檔案不補：英文檔損壞由掃描回報，目標檔損壞由後面的寫入擋下
    with suppress(ValueError):
        fill_missing_json5_lang(dst, english)


def _ftb_lang_base(quests_root: Path, target_path: str, src: Path) -> Path:
    """zh_tw 目標檔的基底：既有 zh_tw → 同位置的 en_us → 目前處理的來源。

    多個來源共用一個目標時，第一個處理的來源不一定是 en_us；若直接拿它當基底，
    它獨有而未翻譯的外語 key 會以原文寫進 zh_tw。
    """
    existing = safe_pack_path(quests_root, target_path)
    if existing.is_file():
        return existing
    return _ftb_lang_english(quests_root, target_path) or src


def _ftb_lang_english(quests_root: Path, target_path: str) -> Path | None:
    """與 zh_tw 目標檔同位置的 en_us 檔；沒有時回傳 ``None``。"""
    parts = list(PurePosixPath(target_path).parts)
    if len(parts) >= 2 and parts[0].lower() == "lang":
        if parts[1].lower() == "zh_tw":
            parts[1] = "en_us"
        elif Path(parts[1]).stem.lower() == "zh_tw":
            parts[1] = "en_us" + Path(parts[1]).suffix
        else:
            return None
        english = safe_pack_path(quests_root, "/".join(parts))
        if english.is_file():
            return english
    return None


def _ftb_lang_target(source_path: str) -> str:
    relative = _safe_relative(source_path)
    parts = list(PurePosixPath(relative).parts)
    if not parts or parts[0].lower() != "lang":
        return relative
    if len(parts) >= 2 and normalize_source_locale(parts[1]) is not None:
        parts[1] = "zh_tw"
    elif len(parts) == 2:
        stem = Path(parts[1]).stem.lower()
        if normalize_source_locale(stem) is not None:
            parts[1] = "zh_tw" + Path(parts[1]).suffix
    return "/".join(parts)


def _validate_output_boundary(root: Path, output: Path) -> None:
    """拒絕會讓發布流程碰到來源的輸出位置。"""
    if output == root:
        raise PackOutputError("輸出目錄不可與來源模組包相同")
    if root in output.parents:
        raise PackOutputError("輸出目錄不可位於來源模組包內")
    if output in root.parents:
        raise PackOutputError("輸出目錄不可包含來源模組包")


def _read_json_object(path: Path) -> dict[str, Any]:
    """讀取既有 JSON object；格式錯誤時拒絕重建覆蓋。"""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PackOutputError(f"既有 KubeJS lang JSON 無法解析：{path}") from exc
    if not isinstance(value, dict):
        raise PackOutputError(f"既有 KubeJS lang JSON 必須是 object：{path}")
    return value


def _validate_output_destination(root: Path, output: Path, scope: str) -> None:
    """確認輸出位置安全，且非空既有目錄屬於本工具管理。"""
    _validate_output_boundary(root, output)
    if not output.exists():
        return
    if not output.is_dir():
        raise PackOutputError(f"輸出路徑不是資料夾：{output}")
    try:
        has_content = any(output.iterdir())
    except OSError as exc:
        raise PackOutputError(f"無法檢查輸出目錄：{output}") from exc
    if not has_content:
        return

    metadata = read_overlay_marker(output)
    if metadata.get("source_root") != str(root) or metadata.get("pack_scope") != scope:
        raise PackOutputError(
            f"輸出目錄 ownership marker 不屬於目前模組包，拒絕整體替換：{output}"
        )


def read_overlay_marker(output: Path) -> dict[str, Any]:
    """讀取 overlay 根目錄的標記檔；不存在、無法解析或格式不符時拒絕。"""
    marker = output / OUTPUT_OWNERSHIP_MARKER
    if marker.is_symlink() or not marker.is_file():
        raise PackOutputError(f"輸出目錄已有未受管內容，拒絕整體替換：{output}")
    try:
        metadata = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PackOutputError(f"輸出目錄 ownership marker 無法解析：{marker}") from exc
    if not isinstance(metadata, dict):
        raise PackOutputError(f"輸出目錄 ownership marker 格式錯誤：{marker}")
    if metadata.get("schema") != _OUTPUT_OWNERSHIP_SCHEMA:
        raise PackOutputError(
            f"輸出目錄 ownership marker 不屬於目前模組包，拒絕整體替換：{output}"
        )
    return metadata


def _write_output_ownership_marker(
    stage: Path,
    pack: _PackView,
    scope: str,
    report: PackOutputReport,
) -> None:
    """在成功發布的快照中記錄輸出目錄的管理身分，以及是否為部分輸出與略過原因。

    ``files`` 逐檔記錄輸出內容與輸出當時模組包現有內容的雜湊，部署前用來確認
    輸出完整、而且模組包在這之後沒有被改過。``provided`` 記錄略過的鍵所依賴的
    繁中內容，``sources`` 記錄譯文依據的來源檔，部署時都必須相同。
    """
    marker = stage / OUTPUT_OWNERSHIP_MARKER
    marker.write_text(
        json.dumps(
            {
                "schema": _OUTPUT_OWNERSHIP_SCHEMA,
                "source_root": str(pack.root),
                "pack_scope": scope,
                "status": report.status,
                "files": _output_file_hashes(stage, pack),
                "sources": report.source_sha256,
                "provided": {
                    "namespaces": report.provided_namespaces,
                    "sha256": report.provided_sha256,
                },
                "manual_kept": report.manual_kept,
                "held_back": report.held_back,
                "held_back_left": report.held_back_left,
                "managed_deleted": report.managed_deleted,
                "skipped_groups": [group.as_dict() for group in report.skipped_groups],
                "untranslated_fields": report.untranslated_fields,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _planned_source_hashes(
    pack: _PackView, plans: list[_PlannedTranslation]
) -> dict[str, str]:
    """本次判斷依據的來源檔，在模組包現有內容的雜湊。"""
    relatives = {
        pack.shown(source).relative_to(pack.root).as_posix()
        for source in _plan_sources(pack, plans)
    }
    return {relative: pack.base_hash(relative) for relative in sorted(relatives)}


def _output_file_hashes(stage: Path, pack: _PackView) -> dict[str, dict[str, str]]:
    files: dict[str, dict[str, str]] = {}
    for path in sorted(stage.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(stage).as_posix()
        files[relative] = {
            "sha256": _sha256(path),
            "base_sha256": pack.base_hash(relative),
        }
    return files


def _recover_interrupted_publish(
    output: Path,
    source_root: Path,
    pack_scope: str,
    progress: Callable[[str], None] | None,
) -> None:
    """上次發布在兩次改名之間被中止時，把留在旁邊的舊輸出接回原位。

    只在輸出目錄不存在、而且剛好有一份屬於這個模組包的備份時處理；有多份時無法判斷
    哪一份才對，停下來讓使用者選。這樣即使這次輸出失敗，上一份完整輸出也還在。
    """
    if output.exists() or not output.parent.is_dir():
        return
    pattern = re.compile(re.escape(f".{output.name}.backup-") + r"[0-9a-f]{32}")
    owned = []
    for path in output.parent.iterdir():
        if not pattern.fullmatch(path.name) or not path.is_dir() or path.is_symlink():
            continue
        try:
            metadata = read_overlay_marker(path)
        except PackOutputError:
            continue
        if (
            metadata.get("source_root") == str(source_root)
            and metadata.get("pack_scope") == pack_scope
        ):
            owned.append(path)
    if len(owned) > 1:
        names = "、".join(sorted(path.name for path in owned))
        raise PackOutputError(
            f"上次發布被中止，留下多份舊輸出，無法判斷要接回哪一份：{output.parent}"
            f"（{names}）。請把要保留的一份改名為 {output.name}，其餘移走後再執行"
        )
    if owned:
        owned[0].replace(output)
        _note(progress, f"♻️ 上次發布被中止，已接回上一份輸出：{output}")


def _publish_stage(
    stage: Path, output: Path, source_root: Path, pack_scope: str
) -> None:
    """以完整快照替換輸出目錄，避免保留上一次輸出的幽靈檔案。"""
    _validate_output_destination(source_root, output, pack_scope)
    backup: Path | None = None
    if output.exists():
        backup = output.with_name(f".{output.name}.backup-{uuid.uuid4().hex}")
        output.replace(backup)
    try:
        stage.replace(output)
    except OSError:
        if backup is not None and not output.exists():
            backup.replace(output)
        raise
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)


def _format_report_error(report: PackOutputReport) -> str:
    parts = ["沒有產生 overlay，請先處理來源驗證問題"]
    if report.stale_sources:
        parts.append("stale=" + ", ".join(report.stale_sources[:5]))
    if report.conflicts:
        parts.append("conflict=" + ", ".join(report.conflicts[:5]))
    if report.unsupported:
        parts.append("unsupported=" + ", ".join(report.unsupported[:5]))
    if report.unapplied:
        parts.append("unapplied=" + ", ".join(report.unapplied[:5]))
    return "；".join(parts)


__all__ = [
    "BASE_MISSING",
    "OUTPUT_OWNERSHIP_MARKER",
    "PackOutputError",
    "PackOutputReport",
    "SkippedOutputGroup",
    "export_pack_overlay",
    "overlay_target_path",
    "read_overlay_marker",
    "safe_pack_path",
    "source_is_unreadable",
]
