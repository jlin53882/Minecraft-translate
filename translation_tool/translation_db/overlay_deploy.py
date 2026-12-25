"""把已發布的 KubeJS overlay 部署到模組包，並可完整回復。

流程固定為：預覽（只讀）→ 備份並寫入日誌 → 逐檔原子替換。任一步失敗就自動回復；
程式被強制中止時，備份資料夾內的日誌仍足以回復；回復本身被中止時，以同一份備份再執行一次即可。

部署途中模組包內會有「部署中」標記（見 ``managed_kubejs``），完成或回復後移除。

只新增或取代 overlay 列出的檔案，不刪除模組包的任何檔案；要移除的舊譯文由輸出階段以
「還原後的內容」取代（見 ``managed_kubejs``）。
"""

from __future__ import annotations

import glob
import hashlib
import json
import re
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from translation_tool.core.kubejs_translator_state import atomic_write_bytes
from translation_tool.translation_db.managed_kubejs import (
    DEPLOYING_MARKER,
    MANAGED_DIR,
    ManagedKubejsError,
    content_hash,
    load_managed_files,
    managed_status,
    manifest_keeping,
    manifest_with_reapply,
    parse_managed_files,
    restore_managed_files,
    same_entries,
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
_ROLLBACK_STATE = "rollback.json"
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
    managed: tuple[tuple[str, str], ...] = ()  # 先前部署過的檔案與目前內容的雜湊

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
            "managed": self.managed,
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


# 回復的一步：目標、動手前應有的雜湊、要寫入的內容（``None`` 為移除）
_RestoreStep = tuple[str, str, bytes | None]


@dataclass
class RollbackReport:
    """回復結果；``conflicts`` 不為空且沒有要求略過時，沒有動任何檔案。"""

    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    set_aside: list[str] = field(default_factory=list)  # 被重建的紀錄原內容存放處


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
    manual, deleted, managed = _manual_state(root, marker)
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
        managed=managed,
    )


def _mod_files(root: Path) -> tuple[tuple[str, int, int], ...]:
    stats = ((jar.name, jar.stat()) for jar in sorted((root / "mods").glob("*.jar")))
    return tuple((name, stat.st_size, stat.st_mtime_ns) for name, stat in stats)


def _manual_state(
    root: Path, marker: Mapping[str, Any]
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, str], ...]]:
    """手動修改、被刪除的檔案，以及所有受管檔案目前的雜湊；紀錄不可用時退回輸出當時的清單。

    雜湊包含本次沒有候選譯文、不會寫入的檔案：預覽之後它們又改變時，預覽就過期了。

    紀錄損壞會由 ``conflicts`` 擋下；上次部署未完成時重新套用同一份 overlay 是正常的接續方式。
    """
    kubejs = root / "kubejs"
    listed = (
        tuple(marker.get("manual_kept", ())),
        tuple(marker.get("managed_deleted", ())),
    )
    try:
        managed = load_managed_files(kubejs, allow_interrupted=True)
    except ManagedKubejsError:
        return *listed, ()
    try:
        restored = restore_managed_files(kubejs, managed)
    except ManagedKubejsError as exc:
        raise OverlayDeployError(str(exc)) from exc
    current = tuple(
        (name, restored[name].current_sha256 if name in restored else BASE_MISSING)
        for name in sorted(managed)
    )
    if (kubejs / DEPLOYING_MARKER).exists():
        return *listed, current
    status = managed_status(managed, restored)
    return status.manual, status.deleted, current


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
            "預覽之後資源包、啟用順序、模組、部署紀錄或先前部署的檔案又被改過，沒有寫入；請重新預覽"
        )
    changes = plan.pending
    _remove_interrupted_leftovers(plan.pack_root)
    backup = _new_backup_folder(plan.pack_root, backup_root)
    tag = _write_backup(plan.pack_root, backup, changes)
    written: set[str] = set()
    try:
        _mark_deploying(plan.pack_root, backup, tag)
        for change in changes:
            if on_file is not None:
                on_file(change.target)
            content = change.source.read_bytes()
            if content_hash(content) != change.after:
                raise OSError(f"要部署的檔案在寫入途中被改過：{change.source}")
            if _current_hash(plan.pack_root, change.target) != change.before:
                raise OSError(f"模組包檔案在寫入途中被改過：{change.target}")
            written.add(change.target)
            atomic_write_bytes(
                _target_path(plan.pack_root, change.target), content, tag=tag
            )
        _check_deployed(plan)
        _remove_file(plan.pack_root, _MARKER_TARGET)
    except BaseException as exc:
        state = _recover_failed_deployment(backup, plan.pack_root, written)
        if isinstance(exc, OSError):
            raise OverlayDeployError(f"部署失敗（{exc}）；{state}") from exc
        raise
    return backup


def _check_deployed(plan: DeploymentPlan) -> None:
    """結束前確認寫入的檔案正確，而且沒有寫入的受管檔案仍和預覽時相同。"""
    expected = {_DEPLOYED_ROOT + name: digest for name, digest in plan.managed}
    expected.update({change.target: change.after for change in plan.changes})
    for target, digest in expected.items():
        if _current_hash(plan.pack_root, target) != digest:
            raise OSError(f"部署途中檔案又被改過：{target}")


def _new_backup_folder(root: Path, backup_root: str | Path) -> Path:
    folder = Path(backup_root).expanduser().resolve()
    if folder.is_relative_to(root / "kubejs"):
        raise OverlayDeployError("備份資料夾不可放在模組包的 kubejs 內")
    return folder / f"deploy-{uuid.uuid4().hex[:12]}"


def _mark_deploying(root: Path, backup: Path, tag: str) -> None:
    content = json.dumps({"backup": str(backup)}, ensure_ascii=False).encode("utf-8")
    atomic_write_bytes(_target_path(root, _MARKER_TARGET), content, tag=tag)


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
    note = ""
    if report.set_aside:
        note = (
            "；寫入期間部署紀錄被其他程式改過，"
            f"改過的內容存放在：{'、'.join(report.set_aside)}"
        )
    if report.conflicts:
        return (
            "已回復其他檔案；寫入期間被其他程式修改的檔案保留現狀："
            f"{'、'.join(report.conflicts[:5])}；備份：{backup}{note}"
        )
    return f"模組包已回復到部署前{note}"


def _write_backup(root: Path, backup: Path, changes: tuple[FileChange, ...]) -> str:
    """先存好所有原檔，最後才寫日誌；日誌存在就代表備份完整。

    回傳這次部署專用的暫存檔標籤；中止後只清理帶有這個標籤的暫存檔，不碰其他檔案。
    """
    tag = uuid.uuid4().hex[:12]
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
        entry = {
            "target": change.target,
            "before": change.before,
            "after": change.after,
            "saved": saved,
        }
        if change.target.startswith(_RECORD_ROOT):
            # 保留衝突檔案的回復要合併兩份紀錄；不能依賴模組包裡可能只剩一半的內容
            entry["deployed"] = f"files/{index}-deployed"
            content = change.source.read_bytes()
            if content_hash(content) != change.after:
                raise OverlayDeployError(
                    f"要部署的檔案已被改過，沒有寫入：{change.source}"
                )
            atomic_write_bytes(backup / entry["deployed"], content)
        files.append(entry)
    interrupted = _marked_backup(root)
    journal = {
        "schema": _JOURNAL_SCHEMA,
        "pack_root": str(root),
        "files": files,
        "tag": tag,
        # 部署前就有另一次未完成的部署時，回復後要還原成那個狀態
        "interrupted": "" if interrupted is None else str(interrupted),
    }
    atomic_write_bytes(
        backup / _JOURNAL,
        json.dumps(journal, ensure_ascii=False, indent=1).encode("utf-8"),
    )
    return tag


def rollback_overlay_deployment(
    backup: str | Path, pack_root: str | Path, *, skip_conflicts: bool = False
) -> RollbackReport:
    """只回復這次部署動過的檔案；可在完成後或中途中止後執行，重複執行結果相同。

    部署之後又被改過的檔案列入 ``conflicts``。預設只要有衝突就什麼都不動；
    ``skip_conflicts=True`` 時保留那些檔案，其餘照常回復；保留的檔案可能仍含本工具寫入的譯文，
    所以部署紀錄也保留它們的項目，之後才不會把譯文當成原文。

    回復後的紀錄由備份算出，寫入順序是其他檔案、原始檔、紀錄、不再需要的原始檔，核對後才移除
    「部署中」標記。任何一步被中止，掃描都會先停止，以同一份備份再執行一次即可完成。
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
    unfinished = marked is not None
    records = {
        entry["target"]: entry
        for entry in journal["files"]
        if entry["target"].startswith(_RECORD_ROOT)
    }
    files = [entry for entry in journal["files"] if entry["target"] not in records]
    changes = _files_to_restore(root, folder, files, report)
    kept = [t for t in report.conflicts if written is None or t in written]
    state = _rollback_state(folder, root, records, unfinished=unfinished)
    foreign = not _is_own_manifest(root, records, state, unfinished=unfinished)
    if foreign:
        report.conflicts.append(_MANIFEST_TARGET)
    if report.conflicts and not skip_conflicts:
        return report
    _remove_leftovers(root, journal)
    if foreign:
        # 紀錄在部署後被其他動作改過：整組保留，它引用的原始檔也不動
        _check_records(root)
    else:
        _keep_deployed_records(folder, root, journal["files"])
        _set_aside_manifest(folder, root, records, state, report)
        if not unfinished:
            kept = _still_recorded(root, folder, records, kept)
        merged = kept if state["records_deployed"] else []
        changes.extend(_records_to_restore(root, folder, records, merged, state))
    if changes:
        # 回復途中被中止時，紀錄和檔案可能對不上；標記讓掃描先停止，再執行一次回復即可接續
        atomic_write_bytes(
            folder / _ROLLBACK_STATE, json.dumps(state, indent=1).encode("ascii")
        )
        _mark_deploying(root, folder, journal["tag"])
        _restore_files(root, changes, report, journal["tag"])
    if unfinished or changes:
        _finish_rollback(root, journal)
    return report


def _finish_rollback(root: Path, journal: Mapping[str, Any]) -> None:
    """確認紀錄可用後才結束「部署中」狀態；部署前就有未完成的部署時，標記改回指向它。"""
    if journal["interrupted"]:
        _mark_deploying(root, Path(journal["interrupted"]), journal["tag"])
        return
    if (root / _MANIFEST_TARGET).is_file():
        _check_records(root)
    _remove_file(root, _MARKER_TARGET)


def _still_recorded(
    root: Path, folder: Path, records: Mapping[str, dict[str, str]], kept: list[str]
) -> list[str]:
    """目前紀錄仍記著這次部署內容的檔案。

    部署已回復完成之後才修改的檔案不含譯文，再次回復時不可又把它列為本工具寫入。
    """
    entry = records.get(_MANIFEST_TARGET)
    if not kept or entry is None or not (root / _MANIFEST_TARGET).is_file():
        return []
    deployed = _backup_content(folder, entry, "deployed", entry["after"])
    current = (root / _MANIFEST_TARGET).read_bytes()
    names = same_entries(current, deployed)
    return [target for target in kept if target.removeprefix(_DEPLOYED_ROOT) in names]


def _keep_deployed_records(
    folder: Path, root: Path, files: list[dict[str, str]]
) -> None:
    """備份沒有部署後的紀錄時，從仍是那一份內容的模組包補進備份，回復中斷後才能接續。"""
    for index, entry in enumerate(files):
        if not entry["target"].startswith(_RECORD_ROOT) or "deployed" in entry:
            continue
        name = f"files/{index}-deployed"
        path = _target_path(root, entry["target"])
        if not (folder / name).is_file():
            content = path.read_bytes() if path.is_file() else None
            if content is None or content_hash(content) != entry["after"]:
                continue
            atomic_write_bytes(folder / name, content)
        entry["deployed"] = name


def _restore_files(
    root: Path, changes: list[_RestoreStep], report: RollbackReport, tag: str
) -> None:
    """依序寫入；檔案在比對之後又被改過就停止，不覆蓋。"""
    for target, current, content in changes:
        if _current_hash(root, target) != current:
            raise OverlayDeployError(f"回復途中檔案又被改過，已停止：{target}")
        if content is None:
            _remove_file(root, target)
            report.removed.append(target)
        else:
            atomic_write_bytes(_target_path(root, target), content, tag=tag)
            report.restored.append(target)
    for target, _before, content in changes:
        expected = BASE_MISSING if content is None else content_hash(content)
        if _current_hash(root, target) != expected:
            raise OverlayDeployError(f"回復後的內容不符，請再執行一次回復：{target}")


def _files_to_restore(
    root: Path, folder: Path, files: list[dict[str, str]], report: RollbackReport
) -> list[_RestoreStep]:
    """仍是部署內容、需要回復的檔案；其餘記入 ``report``。"""
    changes: list[_RestoreStep] = []
    for entry in files:
        target, before = entry["target"], entry["before"]
        current = _current_hash(root, target)
        if current == before:
            report.unchanged.append(target)
        elif current != entry["after"]:
            report.conflicts.append(target)
        else:
            changes.append((target, current, _saved_content(folder, entry)))
    return changes


def _saved_content(folder: Path, entry: Mapping[str, str]) -> bytes | None:
    """部署前的內容；當時沒有這個檔案時為 ``None``。"""
    if entry["before"] == BASE_MISSING:
        return None
    return _backup_content(folder, entry, "saved", entry["before"])


def _backup_content(
    folder: Path, entry: Mapping[str, str], field_name: str, digest: str
) -> bytes:
    try:
        content = (folder / entry[field_name]).read_bytes()
    except (OSError, KeyError) as exc:
        raise OverlayDeployError(
            f"備份不完整，沒有回復任何檔案：{entry['target']}（{exc}）"
        ) from exc
    if content_hash(content) != digest:
        raise OverlayDeployError(f"備份內容已損壞，沒有回復任何檔案：{entry['target']}")
    return content


def _rollback_state(
    folder: Path, root: Path, records: Mapping[str, dict[str, str]], *, unfinished: bool
) -> dict[str, Any]:
    """回復開始時的判斷與本工具寫過的紀錄雜湊；重試時沿用，不從做到一半的檔案重新推測。

    ``records_deployed`` 為 False 代表部署在紀錄寫完之前就中止，其他檔案當時還沒有動過。
    """
    path = folder / _ROLLBACK_STATE
    if path.is_file():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            return {
                "records_deployed": bool(state["records_deployed"]),
                "manifests": list(state["manifests"]),
            }
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise OverlayDeployError(f"回復進度無法讀取：{path}（{exc}）") from exc
    partial = unfinished and any(
        _current_hash(root, target) == entry["before"]
        for target, entry in records.items()
    )
    return {"records_deployed": not partial, "manifests": []}


def _is_own_manifest(
    root: Path,
    records: Mapping[str, dict[str, str]],
    state: Mapping[str, Any],
    *,
    unfinished: bool,
) -> bool:
    """目前的紀錄是否由這次部署或它的回復寫入。

    部署或回復沒有完成時，缺少或無法使用的紀錄是半成品，可由備份重建。
    """
    entry = records.get(_MANIFEST_TARGET)
    if entry is None:
        return True
    current = _current_hash(root, _MANIFEST_TARGET)
    if current in {entry["before"], entry["after"], *state["manifests"]}:
        return True
    if not unfinished:
        return False
    try:
        load_managed_files(root / "kubejs", allow_interrupted=True)
    except ManagedKubejsError:
        return True
    return False


def _set_aside_manifest(
    folder: Path,
    root: Path,
    records: Mapping[str, dict[str, str]],
    state: Mapping[str, Any],
    report: RollbackReport,
) -> None:
    """重建紀錄前，把不是本工具寫入的內容另存到備份：它可能是其他程式的修改。"""
    entry = records.get(_MANIFEST_TARGET)
    path = _target_path(root, _MANIFEST_TARGET)
    if entry is None or not path.is_file():
        return
    content = path.read_bytes()
    digest = content_hash(content)
    if digest not in {entry["before"], entry["after"], *state["manifests"]}:
        saved = folder / f"manifest-{digest[:12]}.json"
        atomic_write_bytes(saved, content)
        report.set_aside.append(str(saved))


def _records_to_restore(
    root: Path,
    folder: Path,
    records: Mapping[str, dict[str, str]],
    kept: list[str],
    state: dict[str, Any],
) -> list[_RestoreStep]:
    """回復紀錄與原始檔的步驟；內容全部來自備份或雜湊相符的原始檔，缺任何一份就先停止。

    原始檔以內容雜湊命名，內容不符就是損壞，直接以正確內容取代。
    """
    entry = records.get(_MANIFEST_TARGET)
    if entry is None:
        return []
    manifest, originals = _saved_content(folder, entry), frozenset()
    if kept:
        manifest, originals = manifest_keeping(
            manifest,
            _backup_content(folder, entry, "deployed", entry["after"]),
            [target.removeprefix(_DEPLOYED_ROOT) for target in kept],
        )
    needed = {f"{_RECORD_ROOT}originals/{digest}": digest for digest in originals}
    changes: list[_RestoreStep] = []
    for target, digest in sorted(needed.items()):
        current = _current_hash(root, target)
        if current != digest:
            source = records.get(target, {"target": target})
            content = _backup_content(folder, source, "deployed", digest)
            changes.append((target, current, content))
    wanted = BASE_MISSING if manifest is None else content_hash(manifest)
    current = _current_hash(root, _MANIFEST_TARGET)
    if current != wanted:
        changes.append((_MANIFEST_TARGET, current, manifest))
    if wanted not in state["manifests"]:
        state["manifests"].append(wanted)
    for target, item in records.items():
        if target == _MANIFEST_TARGET or target in needed:
            continue
        current = _current_hash(root, target)
        if current != item["before"]:
            changes.append((target, current, _saved_content(folder, item)))
    return changes


def _check_records(root: Path) -> None:
    """紀錄與它引用的原始檔都可讀且一致才算完成；否則保留標記與現狀。"""
    try:
        load_managed_files(root / "kubejs", allow_interrupted=True)
    except ManagedKubejsError as exc:
        raise OverlayDeployError(str(exc)) from exc


def _remove_interrupted_leftovers(root: Path) -> None:
    """接續未完成的部署前，清掉那一次留下的暫存檔。

    它的日誌無法使用或檔案移除不了時留著：暫存檔不會被遊戲載入，不必因此停止部署。
    """
    interrupted = _marked_backup(root)
    if interrupted is None:
        return
    try:
        _remove_leftovers(root, _read_journal(interrupted, root))
    except (OSError, OverlayDeployError):
        return


def _remove_leftovers(root: Path, journal: Mapping[str, Any]) -> None:
    """清掉程式被終止時留在目標旁邊的暫存檔；檔名帶有該次部署的標籤才是本工具建立的。"""
    if not journal["tag"]:
        return
    for target in (*(e["target"] for e in journal["files"]), _MARKER_TARGET):
        path = _target_path(root, target)
        pattern = f".{glob.escape(path.name)}.{journal['tag']}.*.tmp"
        for leftover in list(path.parent.glob(pattern)):
            _remove_file(root, leftover.relative_to(root).as_posix())


def _read_journal(folder: Path, root: Path) -> dict[str, Any]:
    try:
        journal = json.loads((folder / _JOURNAL).read_text(encoding="utf-8"))
        if journal["schema"] != _JOURNAL_SCHEMA:
            raise ValueError("格式不符")
        if Path(journal["pack_root"]) != root:
            raise ValueError(f"屬於另一個模組包：{journal['pack_root']}")
        tag = journal.get("tag", "")
        if not re.fullmatch(r"[0-9a-f]*", tag):
            raise ValueError("暫存檔標籤不符")
        return {
            "interrupted": "",
            **journal,
            "tag": tag,
            "files": list(journal["files"]),
        }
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
            "effect": "同意讓這些腳本重新套用譯文；內容不變，下次輸出與部署才會更新。"
            "同意只適用目前內容，部署前再修改就恢復保護",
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
    manifest = b""
    try:
        managed = load_managed_files(kubejs)
        if managed:
            # 檢查、預覽與要寫入的紀錄都來自同一次讀取
            manifest = (root / _MANIFEST_TARGET).read_bytes()
            managed = parse_managed_files(manifest, kubejs / MANAGED_DIR)
        restored = restore_managed_files(kubejs, managed)
    except (ManagedKubejsError, OSError, ValueError, KeyError, TypeError) as exc:
        raise OverlayDeployError(str(exc)) from exc
    found: dict[str, str] = {}
    for script in scripts:
        relative = script.replace("\\", "/").removeprefix(_DEPLOYED_ROOT)
        entry = managed.get(relative)
        if entry is None or entry.keys is not None or entry.original is None:
            raise OverlayDeployError(f"不是本工具部署過的腳本：{script}")
        if relative not in restored:
            raise OverlayDeployError(f"腳本已被刪除，不會重新建立：{script}")
        current = restored[relative].current_sha256
        original = content_hash(entry.original)
        if restored[relative].reapply_allowed:
            raise OverlayDeployError(f"已同意重新套用，照常輸出即可：{script}")
        if current == entry.sha256:
            raise OverlayDeployError(f"腳本沒有手動修改，照常輸出即可：{script}")
        if current != original:
            raise OverlayDeployError(
                f"無法確認 {script} 是手動修改還是模組包的新版，沒有處理；要放棄修改時，"
                f"先自行換回原文（kubejs/{MANAGED_DIR}/originals/{original}）再執行"
            )
        found[relative] = current
    return ScriptReapplyPlan(
        root,
        {_DEPLOYED_ROOT + relative: digest for relative, digest in found.items()},
        content_hash(manifest),
        manifest_with_reapply(manifest, kubejs, found),
    )


def apply_script_reapply(plan: ScriptReapplyPlan, backup_root: str | Path) -> Path:
    """記下預覽過的同意，回傳可用來回復的備份資料夾。"""
    root = plan.pack_root
    if plan_script_reapply(root, tuple(plan.scripts)).plan_id != plan.plan_id:
        raise OverlayDeployError("預覽之後腳本或部署紀錄又被改過，沒有寫入")
    backup = _new_backup_folder(root, backup_root)
    source = backup / "manifest.json"
    atomic_write_bytes(source, plan.manifest)
    change = FileChange(
        _MANIFEST_TARGET, source, plan.manifest_before, content_hash(plan.manifest)
    )
    tag = _write_backup(root, backup, (change,))
    for target, digest in {
        **plan.scripts,
        _MANIFEST_TARGET: plan.manifest_before,
    }.items():
        if _current_hash(root, target) != digest:
            raise OverlayDeployError(f"寫入前檔案又被改過，沒有寫入：{target}")
    atomic_write_bytes(_target_path(root, _MANIFEST_TARGET), plan.manifest, tag=tag)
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
