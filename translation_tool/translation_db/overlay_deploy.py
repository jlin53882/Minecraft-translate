"""把已發布的 KubeJS overlay 部署到模組包，並可完整回復。

流程固定為：預覽（只讀）→ 備份並寫入日誌 → 逐檔原子替換。任一步失敗就自動回復；
程式被強制中止時，備份資料夾內的日誌仍足以回復。

部署途中模組包內會有「部署中」標記（見 ``managed_kubejs``），完成或回復後移除。

只新增或取代 overlay 列出的檔案，不刪除模組包的任何檔案；要移除的舊譯文由輸出階段以
「還原後的內容」取代（見 ``managed_kubejs``）。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from translation_tool.core.kubejs_translator_state import atomic_write_bytes
from translation_tool.translation_db.managed_kubejs import (
    DEPLOYING_MARKER,
    MANAGED_DIR,
    ManagedFile,
    ManagedKubejsError,
    content_hash,
    load_managed_files,
    managed_status,
    manifest_without,
    parse_managed_files,
    restore_managed_files,
    write_managed_files,
)
from translation_tool.translation_db.mod_provided import (
    provided_digest,
    provided_lang_values,
)
from translation_tool.translation_db.pack_output import (
    BASE_MISSING,
    OUTPUT_OWNERSHIP_MARKER,
    PackOutputError,
    read_overlay_marker,
    safe_pack_path,
)
from translation_tool.translation_db.resource_pack_impact import (
    PackImpact,
    ReplacedText,
    assess_resource_packs,
)

_JOURNAL = "journal.json"
_JOURNAL_SCHEMA = "minecraft_translate.overlay_deployment.v1"
_DEPLOYED_ROOT = "kubejs/"
_QUEST_ROOT = "config/ftbquests/"
_RECORD_ROOT = f"kubejs/{MANAGED_DIR}/"
_MANIFEST_TARGET = f"{_RECORD_ROOT}manifest.json"
_MARKER_TARGET = f"kubejs/{DEPLOYING_MARKER}"


class OverlayDeployError(RuntimeError):
    """overlay 不完整、模組包已被改過，或寫入失敗；訊息會說明模組包目前的狀態。"""


@dataclass(frozen=True)
class FileChange:
    """一個要新增或取代的檔案；語系檔另列逐鍵差異。"""

    target: str
    source: Path
    before: str  # 現有內容的雜湊；檔案不存在時為 BASE_MISSING
    after: str
    keys_added: tuple[str, ...] = ()
    keys_changed: tuple[str, ...] = ()
    keys_removed: tuple[str, ...] = ()

    @property
    def action(self) -> str:
        if self.before == self.after:
            return "same"
        return "add" if self.before == BASE_MISSING else "change"


@dataclass(frozen=True)
class DeploymentPlan:
    """部署預覽；``refusals`` 不為空時不可套用。

    ``impact`` 是對資源包文字的影響；文字或檔案會被取代的資源包，要由使用者列在
    ``replace_packs`` 才算同意。同意取代不代表已啟用新資源包，也不代表可以停用舊資源包。
    """

    pack_root: Path
    overlay: Path
    changes: tuple[FileChange, ...]
    impact: PackImpact
    provided: Mapping[str, Any]
    sources: Mapping[str, str]
    conflicts: tuple[str, ...] = ()
    manual_kept: tuple[str, ...] = ()
    managed_deleted: tuple[str, ...] = ()
    inactive_resource_pack: str = ""
    resource_pack: Path | None = None
    replace_packs: frozenset[str] = frozenset()
    mods: tuple[tuple[str, int, int], ...] = ()  # jar 檔名、大小與修改時間

    @property
    def replaced_texts(self) -> Mapping[str, tuple[ReplacedText, ...]]:
        return self.impact.replaced

    @property
    def unconfirmed_packs(self) -> tuple[str, ...]:
        names = self.impact.packs_to_confirm
        return tuple(name for name in names if name not in self.replace_packs)

    @property
    def pending(self) -> tuple[FileChange, ...]:
        return tuple(change for change in self.changes if change.action != "same")

    @property
    def refusals(self) -> tuple[str, ...]:
        """目前不能套用的原因。"""
        return tuple(
            reason
            for reason in (
                _conflict_refusal(self),
                _unreadable_refusal(self),
                _inactive_refusal(self),
                _consent_refusal(self),
            )
            if reason
        )

    @property
    def plan_id(self) -> str:
        """預覽內容的識別；任何輸入改變就不同。使用者的同意範圍不影響識別。"""
        state = {
            "preview": self._preview(),
            "files": [[c.target, c.before, c.after] for c in self.changes],
            "sources": dict(self.sources),
            "packs": self.impact.enabled,
            "mods": self.mods,
        }
        text = json.dumps(state, ensure_ascii=True, sort_keys=True)
        return hashlib.sha256(text.encode("ascii")).hexdigest()[:16]

    def as_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "can_apply": not self.refusals,
            "refusals": list(self.refusals),
            "unconfirmed_packs": list(self.unconfirmed_packs),
            **self._preview(),
        }

    def _preview(self) -> dict[str, Any]:
        return {
            "pack_root": str(self.pack_root),
            "add": [c.target for c in self.changes if c.action == "add"],
            "change": [c.target for c in self.changes if c.action == "change"],
            "same": [c.target for c in self.changes if c.action == "same"],
            "keys": {
                c.target: {
                    "added": list(c.keys_added),
                    "changed": list(c.keys_changed),
                    "removed": list(c.keys_removed),
                }
                for c in self.changes
                if c.keys_added or c.keys_changed or c.keys_removed
            },
            "manual_kept": list(self.manual_kept),
            "managed_deleted": list(self.managed_deleted),
            "conflicts": list(self.conflicts),
            "inactive_resource_pack": self.inactive_resource_pack,
            **self.impact.as_dict(),
        }


@dataclass
class RollbackReport:
    """回復結果；``conflicts`` 不為空且沒有要求略過時，沒有動任何檔案。"""

    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)


def plan_overlay_deployment(
    overlay: str | Path,
    pack_root: str | Path,
    *,
    resource_pack: str | Path | None = None,
    replace_packs: Collection[str] = (),
) -> DeploymentPlan:
    """檢查 overlay 完整性並比對模組包現況；不寫入任何檔案。

    輸出之後模組包又被改過的檔案（含譯文依據的來源檔）列為衝突：那些修改沒有被輸出階段考慮到，覆蓋會遺失。
    ``resource_pack`` 是要一起放進 ``resourcepacks/`` 的資源包，指定了卻不存在就拒絕，
    不會改用其他版本；它還沒在 ``options.txt`` 啟用時記在 ``inactive_resource_pack``，由使用者
    在遊戲內啟用。overlay 略過的鍵必須仍由相同的模組與資源包內容提供，否則拒絕。
    預覽可以列出風險，能不能套用看 ``DeploymentPlan.refusals``。
    """
    overlay_root = Path(overlay).expanduser().resolve()
    root = Path(pack_root).expanduser().resolve()
    if not root.is_dir():
        raise OverlayDeployError(f"模組包根目錄不存在：{root}")
    marker = _checked_marker(overlay_root)
    changes: list[FileChange] = []
    conflicts: list[str] = []
    # 部署紀錄先寫：途中中止時，已寫入的譯文一定有紀錄可以辨認
    targets = sorted(
        marker["files"].items(),
        key=lambda item: (not item[0].startswith(_RECORD_ROOT), item[0]),
    )
    for target, hashes in targets:
        if target.startswith(_QUEST_ROOT):
            # 任務檔沒有部署紀錄，部署後再掃描會把譯文當成原文
            raise OverlayDeployError(
                "FTB 任務檔不支援以此方式部署，請只選 KubeJS 重新輸出；"
                f"任務檔維持原樣：{target}"
            )
        if not target.startswith(_DEPLOYED_ROOT):
            raise OverlayDeployError(f"overlay 含有不允許的部署位置：{target}")
        change = _file_change(root, target, overlay_root / target, hashes["sha256"])
        changes.append(change)
        if change.before not in {hashes["base_sha256"], change.after}:
            conflicts.append(target)
    pack = Path(resource_pack) if resource_pack is not None else None
    if pack is not None:
        changes.append(_resource_pack_change(root, pack))
    _check_provided(root, marker["provided"], pack)
    # 同時是輸出目標的來源（例如腳本）已在上面逐檔比對
    sources = {
        target: digest
        for target, digest in marker["sources"].items()
        if target not in marker["files"]
    }
    conflicts.extend(_changed_sources(root, sources))
    try:
        impact = assess_resource_packs(root, overlay_root, pack)
    except (OSError, ValueError) as exc:
        raise OverlayDeployError(f"無法確認資源包的影響，停止部署：{exc}") from exc
    manual, deleted = _manual_state(root, marker)
    enabled = {name for name, _digest in impact.enabled}
    return DeploymentPlan(
        root,
        overlay_root,
        tuple(changes),
        impact,
        marker["provided"],
        sources,
        conflicts=tuple(conflicts),
        manual_kept=manual,
        managed_deleted=deleted,
        inactive_resource_pack=""
        if pack is None or pack.name in enabled
        else pack.name,
        resource_pack=pack,
        replace_packs=frozenset(replace_packs),
        mods=_mod_files(root),
    )


def _mod_files(root: Path) -> tuple[tuple[str, int, int], ...]:
    stats = ((jar.name, jar.stat()) for jar in sorted((root / "mods").glob("*.jar")))
    return tuple((name, stat.st_size, stat.st_mtime_ns) for name, stat in stats)


def _manual_state(
    root: Path, marker: Mapping[str, Any]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """手動修改與刪除的檔案以模組包現況為準；紀錄不可用時退回輸出當時的清單。

    紀錄損壞會由 ``conflicts`` 擋下；上次部署未完成時重新套用同一份 overlay 是正常的接續方式。
    """
    kubejs = root / "kubejs"
    try:
        managed = load_managed_files(kubejs)
    except ManagedKubejsError:
        return (
            tuple(marker.get("manual_kept", ())),
            tuple(marker.get("managed_deleted", ())),
        )
    status = managed_status(managed, restore_managed_files(kubejs, managed))
    return status.manual, status.deleted


def _changed_sources(root: Path, sources: Mapping[str, str]) -> list[str]:
    """翻譯依據的來源檔中，內容已和輸出時不同（或已不存在）的檔案。"""
    return [
        target
        for target, digest in sources.items()
        if _current_hash(root, target) != digest
    ]


def _check_provided(
    root: Path, provided: Mapping[str, Any], resource_pack: Path | None
) -> None:
    """確認略過的鍵在部署後仍由相同的模組與資源包內容提供；沒有略過任何鍵時不需比對。"""
    namespaces = provided["namespaces"]
    if not namespaces:
        return
    try:
        values = provided_lang_values(root, namespaces, resource_pack)
    except (OSError, ValueError) as exc:
        raise OverlayDeployError(f"無法讀取要一起部署的資源包：{exc}") from exc
    if provided_digest(values, namespaces) != provided["sha256"]:
        raise OverlayDeployError(
            "overlay 略過了模組已有繁中的鍵，但目前的模組、資源包或其順序和輸出時不同；"
            "請以 --resource-pack 指定輸出時使用的資源包，或重新輸出"
        )


def _conflict_refusal(plan: DeploymentPlan) -> str:
    if not plan.conflicts:
        return ""
    return "模組包在輸出之後被改過，請重新輸出再部署：" + "、".join(plan.conflicts[:5])


def _unreadable_refusal(plan: DeploymentPlan) -> str:
    unreadable = plan.impact.unreadable_packs
    if not unreadable:
        return ""
    return "已啟用的資源包有讀不到的語系檔，無法確認會不會蓋掉它的文字：" + "、".join(
        unreadable[:3]
    )


def _inactive_refusal(plan: DeploymentPlan) -> str:
    """新資源包未啟用而文字有衝突時，同意取代也不能套用：之後的順序還沒決定。"""
    different = plan.impact.inactive_conflicts
    if not different:
        return ""
    return (
        f"{plan.inactive_resource_pack} 還沒啟用，而已啟用的其他資源包有 {len(different):,} 個鍵"
        f"文字不同（例如 {'、'.join(different[:3])}）；請先把它放進 resourcepacks，"
        "在遊戲內啟用並移到最上層，關閉遊戲後再部署"
    )


def _consent_refusal(plan: DeploymentPlan) -> str:
    if not plan.unconfirmed_packs:
        return ""
    replacement = plan.impact.replacement
    details = []
    for name in plan.unconfirmed_packs:
        texts = plan.replaced_texts.get(name, ())
        if replacement is not None and replacement.name == name:
            details.append(f"{name} 已有同名但內容不同的檔案，會整個換掉")
        if texts:
            details.append(f"{name} 有 {len(texts):,} 個鍵（例如 {texts[0].key}）")
    return (
        f"部署會取代資源包的文字或檔案，沒有寫入：{'；'.join(details)}；"
        "請在預覽確認差異，同意取代時以 --replace-pack 指定該資源包檔名"
    )


def _checked_marker(overlay: Path) -> dict[str, Any]:
    """讀取標記檔並確認 overlay 內容與輸出當時完全相同。"""
    try:
        marker = read_overlay_marker(overlay)
        listed = {target: entry["sha256"] for target, entry in marker["files"].items()}
        actual = {
            path.relative_to(overlay).as_posix(): content_hash(path.read_bytes())
            for path in overlay.rglob("*")
            if path.is_file() and path != overlay / OUTPUT_OWNERSHIP_MARKER
        }
    except (OSError, PackOutputError, KeyError, TypeError, AttributeError) as exc:
        raise OverlayDeployError(
            f"overlay 沒有可用的檔案清單，請重新輸出：{overlay}（{exc}）"
        ) from exc
    different = sorted(
        target
        for target in listed.keys() | actual.keys()
        if listed.get(target) != actual.get(target)
    )
    if different:
        raise OverlayDeployError(
            "overlay 內容與輸出時不同（缺檔、多檔或被修改），請重新輸出："
            + "、".join(different[:5])
        )
    return marker


def _file_change(root: Path, target: str, source: Path, after: str) -> FileChange:
    path = _target_path(root, target)
    current = path.read_bytes() if path.is_file() else None
    before = BASE_MISSING if current is None else content_hash(current)
    if before == after or not target.endswith("/lang/zh_tw.json"):
        return FileChange(target, source, before, after)
    old, new = _lang_values(current), _lang_values(source.read_bytes())
    return FileChange(
        target,
        source,
        before,
        after,
        tuple(sorted(new.keys() - old.keys())),
        tuple(sorted(key for key in new.keys() & old.keys() if new[key] != old[key])),
        tuple(sorted(old.keys() - new.keys())),
    )


def _resource_pack_change(root: Path, source: Path) -> FileChange:
    if not source.is_file():
        raise OverlayDeployError(f"找不到指定的資源包，停止部署：{source}")
    target = f"resourcepacks/{source.name}"
    return _file_change(root, target, source, content_hash(source.read_bytes()))


def _target_path(root: Path, target: str) -> Path:
    try:
        return safe_pack_path(root, target)
    except PackOutputError as exc:
        raise OverlayDeployError(str(exc)) from exc


def _lang_values(content: bytes | None) -> dict[str, Any]:
    """只供預覽顯示；讀不到的檔案當成沒有鍵。"""
    try:
        values = json.loads((content or b"{}").decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        return {}
    return values if isinstance(values, dict) else {}


def apply_overlay_deployment(
    plan: DeploymentPlan,
    backup_root: str | Path,
    *,
    on_file: Callable[[str], None] | None = None,
) -> Path:
    """套用預覽過的計畫，回傳備份資料夾（回復時使用）。

    寫入前再次核對每個檔案仍是預覽時的內容。寫入途中失敗會自動回復後拋出例外。
    """
    if plan.refusals:
        raise OverlayDeployError("；".join(plan.refusals))
    _check_provided(plan.pack_root, plan.provided, plan.resource_pack)
    changed = _changed_sources(plan.pack_root, plan.sources)
    if changed:
        raise OverlayDeployError(
            "預覽之後翻譯來源檔又被改過，沒有寫入：" + "、".join(changed[:5])
        )
    for change in plan.changes:
        if _current_hash(plan.pack_root, change.target) != change.before:
            raise OverlayDeployError(f"預覽之後檔案又被改過，沒有寫入：{change.target}")
        if content_hash(change.source.read_bytes()) != change.after:
            raise OverlayDeployError(f"要部署的檔案已被改過，沒有寫入：{change.source}")
    current = plan_overlay_deployment(
        plan.overlay,
        plan.pack_root,
        resource_pack=plan.resource_pack,
        replace_packs=plan.replace_packs,
    )
    if current.plan_id != plan.plan_id:
        raise OverlayDeployError(
            "預覽之後資源包、啟用順序、模組或部署紀錄又被改過，沒有寫入；請重新預覽"
        )
    changes = plan.pending
    backup = _new_backup_folder(plan.pack_root, backup_root)
    _write_backup(plan.pack_root, backup, changes)
    written: set[str] = set()
    try:
        _mark_deploying(plan.pack_root, backup)
        for change in changes:
            if on_file is not None:
                on_file(change.target)
            content = change.source.read_bytes()
            if content_hash(content) != change.after:
                raise OSError(f"要部署的檔案在寫入途中被改過：{change.source}")
            if _current_hash(plan.pack_root, change.target) != change.before:
                raise OSError(f"模組包檔案在寫入途中被改過：{change.target}")
            written.add(change.target)
            atomic_write_bytes(_target_path(plan.pack_root, change.target), content)
        _remove_file(plan.pack_root, _MARKER_TARGET)
    except BaseException as exc:
        state = _recover_failed_deployment(backup, plan.pack_root, written)
        if isinstance(exc, OSError):
            raise OverlayDeployError(f"部署失敗（{exc}）；{state}") from exc
        raise
    return backup


def _new_backup_folder(root: Path, backup_root: str | Path) -> Path:
    folder = Path(backup_root).expanduser().resolve()
    if folder.is_relative_to(root / "kubejs"):
        raise OverlayDeployError("備份資料夾不可放在模組包的 kubejs 內")
    return folder / f"deploy-{uuid.uuid4().hex[:12]}"


def _mark_deploying(root: Path, backup: Path) -> None:
    content = json.dumps({"backup": str(backup)}, ensure_ascii=False).encode("utf-8")
    atomic_write_bytes(_target_path(root, _MARKER_TARGET), content)


def _marked_backup(root: Path) -> Path | None:
    """模組包裡「部署中」標記指向的備份；沒有未完成的部署時為 ``None``。"""
    path = _target_path(root, _MARKER_TARGET)
    if not path.is_file():
        return None
    try:
        return Path(json.loads(path.read_text(encoding="utf-8"))["backup"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OverlayDeployError(f"部署中標記無法讀取：{path}（{exc}）") from exc


def _recover_failed_deployment(backup: Path, root: Path, written: set[str]) -> str:
    """回復寫到一半的部署，並說明模組包目前的狀態。"""
    try:
        report = _roll_back(backup, root, skip_conflicts=True, written=written)
    except (OSError, OverlayDeployError) as exc:
        return f"自動回復也失敗（{exc}），請排除原因後以此備份回復：{backup}"
    if report.conflicts:
        return (
            "已回復其他檔案；寫入期間被其他程式修改的檔案保留現狀："
            f"{'、'.join(report.conflicts[:5])}；備份：{backup}"
        )
    return "模組包已回復到部署前"


def _write_backup(root: Path, backup: Path, changes: tuple[FileChange, ...]) -> None:
    """先存好所有原檔，最後才寫日誌；日誌存在就代表備份完整。"""
    files = []
    for index, change in enumerate(changes):
        saved = ""
        if change.before != BASE_MISSING:
            content = _target_path(root, change.target).read_bytes()
            if content_hash(content) != change.before:
                raise OverlayDeployError(
                    f"備份途中檔案又被改過，沒有寫入：{change.target}"
                )
            saved = f"files/{index}"
            atomic_write_bytes(backup / saved, content)
        files.append(
            {
                "target": change.target,
                "before": change.before,
                "after": change.after,
                "saved": saved,
            }
        )
    interrupted = _marked_backup(root)
    journal = {
        "schema": _JOURNAL_SCHEMA,
        "pack_root": str(root),
        "files": files,
        # 部署前就有另一次未完成的部署時，回復後要還原成那個狀態
        "interrupted": "" if interrupted is None else str(interrupted),
    }
    atomic_write_bytes(
        backup / _JOURNAL,
        json.dumps(journal, ensure_ascii=False, indent=1).encode("utf-8"),
    )


def rollback_overlay_deployment(
    backup: str | Path, pack_root: str | Path, *, skip_conflicts: bool = False
) -> RollbackReport:
    """只回復這次部署動過的檔案；可在完成後或中途中止後執行，重複執行結果相同。

    部署之後又被改過的檔案列入 ``conflicts``。預設只要有衝突就什麼都不動；
    ``skip_conflicts=True`` 時保留那些檔案，其餘照常回復；保留的檔案可能仍含本工具寫入的譯文，
    所以部署紀錄也保留它們的項目，之後才不會把譯文當成原文。
    """
    return _roll_back(
        Path(backup).expanduser().resolve(),
        Path(pack_root).expanduser().resolve(),
        skip_conflicts=skip_conflicts,
    )


def _roll_back(
    folder: Path, root: Path, *, skip_conflicts: bool, written: set[str] | None = None
) -> RollbackReport:
    """``written`` 是確定已寫入的檔案；從備份回復時不知道，全部視為可能已寫入。"""
    report = RollbackReport()
    journal = _read_journal(folder, root)
    marked = _marked_backup(root)
    if marked is not None and marked.name != folder.name:
        raise OverlayDeployError(f"另一次部署沒有完成，請先用它的備份回復：{marked}")
    pending = _files_to_restore(root, folder, journal["files"], report)
    if report.conflicts and not skip_conflicts:
        return report
    kept = [t for t in report.conflicts if written is None or t in written]
    records = _records_after_rollback(root, folder, kept, journal["files"])
    if pending:
        # 回復途中被中止時，紀錄和檔案可能對不上；標記讓掃描先停止，再執行一次回復即可接續
        _mark_deploying(root, folder)
    # 部署紀錄最後才動，途中中止後仍認得出檔案裡的譯文
    pending.sort(key=lambda item: item[0].startswith(_RECORD_ROOT))
    needed: set[str] = set()
    if records:
        originals = (m.original for m in records.values() if m.original is not None)
        needed = {f"{_RECORD_ROOT}originals/{content_hash(o)}" for o in originals}
        needed.add(_MANIFEST_TARGET)
    for target, content in pending:
        if target in needed:
            continue
        if content is None:
            _remove_file(root, target)
            report.removed.append(target)
        else:
            atomic_write_bytes(_target_path(root, target), content)
            report.restored.append(target)
    if records:
        write_managed_files(root / "kubejs", records)
    if journal["interrupted"]:
        _mark_deploying(root, Path(journal["interrupted"]))
    else:
        _remove_file(root, _MARKER_TARGET)
    return report


def _files_to_restore(
    root: Path, folder: Path, files: list[dict[str, str]], report: RollbackReport
) -> list[tuple[str, bytes | None]]:
    """仍是部署內容、需要回復的檔案與原內容（``None`` 為移除）；其餘記入 ``report``。"""
    pending: list[tuple[str, bytes | None]] = []
    for entry in files:
        target, before = entry["target"], entry["before"]
        current = _current_hash(root, target)
        if current == before:
            report.unchanged.append(target)
        elif current != entry["after"]:
            report.conflicts.append(target)
        elif before == BASE_MISSING:
            pending.append((target, None))
        else:
            content = (folder / entry["saved"]).read_bytes()
            if content_hash(content) != before:
                raise OverlayDeployError(f"備份內容已損壞，沒有回復任何檔案：{target}")
            pending.append((target, content))
    return pending


def _records_after_rollback(
    root: Path, folder: Path, kept: list[str], files: list[dict[str, str]]
) -> dict[str, ManagedFile]:
    """部署前的紀錄，加上保留現狀的檔案在這次部署的項目；不需要合併時為空。"""
    if not kept or _MANIFEST_TARGET in kept:
        return {}
    entries = {e["target"]: e for e in files if e["target"].startswith(_RECORD_ROOT)}
    if any(_current_hash(root, t) != e["after"] for t, e in entries.items()):
        # 紀錄排在其他檔案之前寫入；還沒寫完就代表保留的檔案沒有被這次部署動過
        return {}
    if not (root / _MANIFEST_TARGET).is_file():
        return {}
    names = {target.removeprefix(_DEPLOYED_ROOT) for target in kept}
    manifest = entries.get(_MANIFEST_TARGET)
    try:
        deployed = load_managed_files(root / "kubejs", allow_interrupted=True)
        if manifest is None:
            before = deployed
        elif not manifest["saved"]:
            before = {}
        else:
            saved = (folder / manifest["saved"]).read_bytes()
            before = parse_managed_files(saved, root / _RECORD_ROOT)
    except (ManagedKubejsError, OSError, ValueError, KeyError, TypeError) as exc:
        raise OverlayDeployError(f"部署紀錄無法使用，沒有回復任何檔案：{exc}") from exc
    added = {name: entry for name, entry in deployed.items() if name in names}
    return {**before, **added} if added else {}


def _read_journal(folder: Path, root: Path) -> dict[str, Any]:
    try:
        journal = json.loads((folder / _JOURNAL).read_text(encoding="utf-8"))
        if journal["schema"] != _JOURNAL_SCHEMA:
            raise ValueError("格式不符")
        if Path(journal["pack_root"]) != root:
            raise ValueError(f"屬於另一個模組包：{journal['pack_root']}")
        return {"interrupted": "", **journal, "files": list(journal["files"])}
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        raise OverlayDeployError(f"備份日誌無法使用：{folder}（{exc}）") from exc


def _current_hash(root: Path, target: str) -> str:
    path = _target_path(root, target)
    return content_hash(path.read_bytes()) if path.is_file() else BASE_MISSING


def _remove_file(root: Path, target: str) -> None:
    """移除檔案與它留下的空資料夾；資料夾非空或無法移除就停止。"""
    _target_path(root, target).unlink(missing_ok=True)
    parent = root / target
    for _part in Path(target).parts[1:]:
        parent = parent.parent
        try:
            parent.rmdir()
        except OSError:
            return


@dataclass(frozen=True)
class ScriptReapplyPlan:
    """讓指定腳本重新接受譯文的預覽；只改部署紀錄，腳本要等下次輸出與部署才會更新。"""

    pack_root: Path
    scripts: Mapping[str, str]  # 腳本 → 目前內容的雜湊
    manifest_before: str
    manifest: bytes

    @property
    def plan_id(self) -> str:
        state = [
            str(self.pack_root),
            sorted(self.scripts.items()),
            self.manifest_before,
        ]
        return hashlib.sha256(json.dumps(state).encode("ascii")).hexdigest()[:16]

    def as_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "pack_root": str(self.pack_root),
            "scripts": dict(self.scripts),
            "effect": "解除這些腳本的手動修改保護；內容不變，下次輸出與部署時重新套用譯文",
        }


def plan_script_reapply(
    pack_root: str | Path, scripts: Collection[str]
) -> ScriptReapplyPlan:
    """確認每個指定的腳本都已換回紀錄裡的原文；任何一個不符就整批拒絕，不寫入。

    內容既不是部署結果、也不是紀錄裡的原文時，分不出是手動修改還是模組包的新版腳本，
    不可拿紀錄裡的舊原文覆蓋。
    """
    root = Path(pack_root).expanduser().resolve()
    kubejs = root / "kubejs"
    if not scripts:
        raise OverlayDeployError("沒有指定要重新套用的腳本")
    try:
        managed = load_managed_files(kubejs)
    except ManagedKubejsError as exc:
        raise OverlayDeployError(str(exc)) from exc
    found: dict[str, str] = {}
    for script in scripts:
        relative = script.replace("\\", "/").removeprefix(_DEPLOYED_ROOT)
        entry = managed.get(relative)
        if entry is None or entry.keys is not None or entry.original is None:
            raise OverlayDeployError(f"不是本工具部署過的腳本：{script}")
        current = _current_hash(root, _DEPLOYED_ROOT + relative)
        original = content_hash(entry.original)
        if current == BASE_MISSING:
            raise OverlayDeployError(f"腳本已被刪除，不會重新建立：{script}")
        if current == entry.sha256:
            raise OverlayDeployError(f"腳本沒有手動修改，照常輸出即可：{script}")
        if current != original:
            raise OverlayDeployError(
                f"無法確認 {script} 是手動修改還是模組包的新版，沒有處理；要放棄修改時，"
                f"先自行換回原文（kubejs/{MANAGED_DIR}/originals/{original}）再執行"
            )
        found[_DEPLOYED_ROOT + relative] = current
    names = [target.removeprefix(_DEPLOYED_ROOT) for target in found]
    return ScriptReapplyPlan(
        root,
        found,
        _current_hash(root, _MANIFEST_TARGET),
        manifest_without(kubejs, names),
    )


def apply_script_reapply(plan: ScriptReapplyPlan, backup_root: str | Path) -> Path:
    """套用預覽過的解除保護，回傳可用來回復的備份資料夾。"""
    root = plan.pack_root
    if plan_script_reapply(root, tuple(plan.scripts)).plan_id != plan.plan_id:
        raise OverlayDeployError("預覽之後腳本或部署紀錄又被改過，沒有寫入")
    backup = _new_backup_folder(root, backup_root)
    change = FileChange(
        _MANIFEST_TARGET, backup, plan.manifest_before, content_hash(plan.manifest)
    )
    _write_backup(root, backup, (change,))
    atomic_write_bytes(_target_path(root, _MANIFEST_TARGET), plan.manifest)
    return backup


__all__ = [
    "DeploymentPlan",
    "FileChange",
    "OverlayDeployError",
    "RollbackReport",
    "ScriptReapplyPlan",
    "apply_overlay_deployment",
    "apply_script_reapply",
    "plan_overlay_deployment",
    "plan_script_reapply",
    "rollback_overlay_deployment",
]
