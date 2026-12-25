"""把已發布的 KubeJS overlay 部署到模組包，並可完整回復。

流程固定為：預覽（只讀）→ 備份並寫入日誌 → 逐檔原子替換。任一步失敗就自動回復；
程式被強制中止時，備份資料夾內的日誌仍足以回復。

只新增或取代 overlay 列出的檔案，不刪除模組包的任何檔案；要移除的舊譯文由輸出階段以
「還原後的內容」取代（見 ``managed_kubejs``）。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from translation_tool.core.kubejs_translator_state import atomic_write_bytes
from translation_tool.translation_db.managed_kubejs import content_hash
from translation_tool.translation_db.mod_provided import (
    ReplacedText,
    enabled_resource_packs,
    overridden_keys,
    provided_digest,
    provided_lang_values,
    replaced_pack_texts,
)
from translation_tool.translation_db.pack_output import (
    BASE_MISSING,
    OUTPUT_OWNERSHIP_MARKER,
    PackOutputError,
    read_overlay_marker,
    safe_pack_path,
)

_JOURNAL = "journal.json"
_JOURNAL_SCHEMA = "minecraft_translate.overlay_deployment.v1"
_DEPLOYED_ROOT = "kubejs/"
_QUEST_ROOT = "config/ftbquests/"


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
    """部署預覽；``conflicts`` 或 ``unconfirmed_packs`` 不為空時不可套用。

    ``replaced_texts`` 是部署後不再採用的資源包文字；使用者同意取代的資源包列在
    ``replace_packs``。
    """

    pack_root: Path
    changes: tuple[FileChange, ...]
    conflicts: tuple[str, ...] = ()
    manual_kept: tuple[str, ...] = ()
    inactive_resource_pack: str = ""
    resource_pack: Path | None = None
    provided: Mapping[str, Any] = field(default_factory=dict)
    sources: Mapping[str, str] = field(default_factory=dict)
    overlay: Path | None = None
    replaced_texts: Mapping[str, tuple[ReplacedText, ...]] = field(default_factory=dict)
    replace_packs: frozenset[str] = frozenset()

    @property
    def unconfirmed_packs(self) -> tuple[str, ...]:
        return tuple(n for n in self.replaced_texts if n not in self.replace_packs)

    @property
    def pending(self) -> tuple[FileChange, ...]:
        return tuple(change for change in self.changes if change.action != "same")

    def as_dict(self) -> dict[str, Any]:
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
            "conflicts": list(self.conflicts),
            "inactive_resource_pack": self.inactive_resource_pack,
            "replaced_pack_texts": {
                name: [text._asdict() for text in texts]
                for name, texts in self.replaced_texts.items()
            },
            "unconfirmed_packs": list(self.unconfirmed_packs),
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
    其他已啟用資源包的文字會被蓋掉時逐鍵列出；``replace_packs`` 沒有列到的資源包不可套用。
    """
    overlay_root = Path(overlay).expanduser().resolve()
    root = Path(pack_root).expanduser().resolve()
    if not root.is_dir():
        raise OverlayDeployError(f"模組包根目錄不存在：{root}")
    marker = _checked_marker(overlay_root)
    changes: list[FileChange] = []
    conflicts: list[str] = []
    for target, hashes in marker["files"].items():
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
    inactive = ""
    if pack is not None:
        changes.append(_resource_pack_change(root, pack))
        enabled = {path.name for path in enabled_resource_packs(root)}
        inactive = "" if pack.name in enabled else pack.name
    _check_provided(root, marker["provided"], pack)
    # 同時是輸出目標的來源（例如腳本）已在上面逐檔比對
    sources = {
        target: digest
        for target, digest in marker["sources"].items()
        if target not in marker["files"]
    }
    conflicts.extend(_changed_sources(root, sources))
    return DeploymentPlan(
        root,
        tuple(changes),
        tuple(conflicts),
        tuple(marker.get("manual_kept", ())),
        inactive,
        pack,
        marker["provided"],
        sources,
        overlay_root,
        replaced_pack_texts(root, overlay_root, pack),
        frozenset(replace_packs),
    )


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
    """確認略過的鍵在部署後仍由相同的模組與資源包內容提供。"""
    namespaces = provided["namespaces"]
    if not namespaces:
        return
    try:
        values = provided_lang_values(root, namespaces, resource_pack)
        overridden = (
            overridden_keys(root, namespaces, resource_pack) if resource_pack else []
        )
    except (OSError, ValueError) as exc:
        raise OverlayDeployError(f"無法讀取要一起部署的資源包：{exc}") from exc
    if provided_digest(values, namespaces) != provided["sha256"]:
        raise OverlayDeployError(
            "overlay 略過了模組已有繁中的鍵，但目前的模組、資源包或其順序和輸出時不同；"
            "請以 --resource-pack 指定輸出時使用的資源包，或重新輸出"
        )
    if resource_pack and overridden:
        raise OverlayDeployError(
            f"{resource_pack.name} 還沒啟用，而已啟用的其他資源包有 {len(overridden):,} 個鍵"
            f"文字不同（例如 {'、'.join(overridden[:3])}）；請先把它放進 resourcepacks，"
            "在遊戲內啟用並移到最上層，或停用舊的資源包，關閉遊戲後再部署"
        )


def _check_replaced_texts(plan: DeploymentPlan) -> None:
    """其他資源包的文字要使用者同意才取代，而且預覽之後不可再變。"""
    if plan.unconfirmed_packs:
        details = "；".join(
            f"{name} 有 {len(plan.replaced_texts[name]):,} 個鍵"
            f"（例如 {plan.replaced_texts[name][0].key}）"
            for name in plan.unconfirmed_packs
        )
        raise OverlayDeployError(
            f"部署會蓋掉其他已啟用資源包的文字，沒有寫入：{details}；"
            "請在預覽確認逐鍵差異，同意取代時以 --replace-pack 指定該資源包檔名"
        )
    if plan.overlay is not None and plan.replaced_texts != replaced_pack_texts(
        plan.pack_root, plan.overlay, plan.resource_pack
    ):
        raise OverlayDeployError(
            "預覽之後已啟用的資源包或其順序又被改過，沒有寫入；請重新預覽"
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
    if plan.conflicts:
        raise OverlayDeployError(
            "模組包在輸出之後被改過，請重新輸出再部署：" + "、".join(plan.conflicts[:5])
        )
    _check_replaced_texts(plan)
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
    changes = plan.pending
    backup = (
        Path(backup_root).expanduser().resolve() / f"deploy-{uuid.uuid4().hex[:12]}"
    )
    if backup.is_relative_to(plan.pack_root / "kubejs"):
        raise OverlayDeployError("備份資料夾不可放在模組包的 kubejs 內")
    _write_backup(plan.pack_root, backup, changes)
    try:
        for change in changes:
            if on_file is not None:
                on_file(change.target)
            content = change.source.read_bytes()
            if content_hash(content) != change.after:
                raise OSError(f"要部署的檔案在寫入途中被改過：{change.source}")
            if _current_hash(plan.pack_root, change.target) != change.before:
                raise OSError(f"模組包檔案在寫入途中被改過：{change.target}")
            atomic_write_bytes(_target_path(plan.pack_root, change.target), content)
    except BaseException as exc:
        state = _recover_failed_deployment(backup, plan.pack_root)
        if isinstance(exc, OSError):
            raise OverlayDeployError(f"部署失敗（{exc}）；{state}") from exc
        raise
    return backup


def _recover_failed_deployment(backup: Path, root: Path) -> str:
    """回復寫到一半的部署，並說明模組包目前的狀態。"""
    try:
        report = rollback_overlay_deployment(backup, root, skip_conflicts=True)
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
    journal = {"schema": _JOURNAL_SCHEMA, "pack_root": str(root), "files": files}
    atomic_write_bytes(
        backup / _JOURNAL,
        json.dumps(journal, ensure_ascii=False, indent=1).encode("utf-8"),
    )


def rollback_overlay_deployment(
    backup: str | Path, pack_root: str | Path, *, skip_conflicts: bool = False
) -> RollbackReport:
    """只回復這次部署動過的檔案；可在完成後或中途中止後執行，重複執行結果相同。

    部署之後又被改過的檔案列入 ``conflicts``。預設只要有衝突就什麼都不動；
    ``skip_conflicts=True`` 時保留那些檔案，其餘照常回復。
    """
    folder = Path(backup).expanduser().resolve()
    root = Path(pack_root).expanduser().resolve()
    report = RollbackReport()
    pending: list[tuple[str, bytes | None]] = []
    for entry in _read_journal(folder, root):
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
    if report.conflicts and not skip_conflicts:
        return report
    for target, content in pending:
        path = _target_path(root, target)
        if content is None:
            path.unlink()
            _remove_empty_parents(root, target)
            report.removed.append(target)
        else:
            atomic_write_bytes(path, content)
            report.restored.append(target)
    return report


def _read_journal(folder: Path, root: Path) -> list[dict[str, str]]:
    try:
        journal = json.loads((folder / _JOURNAL).read_text(encoding="utf-8"))
        if journal["schema"] != _JOURNAL_SCHEMA:
            raise ValueError("格式不符")
        if Path(journal["pack_root"]) != root:
            raise ValueError(f"屬於另一個模組包：{journal['pack_root']}")
        return list(journal["files"])
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        raise OverlayDeployError(f"備份日誌無法使用：{folder}（{exc}）") from exc


def _current_hash(root: Path, target: str) -> str:
    path = _target_path(root, target)
    return content_hash(path.read_bytes()) if path.is_file() else BASE_MISSING


def _remove_empty_parents(root: Path, target: str) -> None:
    """移除新增檔案留下的空資料夾；非空或無法移除就停止。"""
    parent = root / target
    for _part in Path(target).parts[1:]:
        parent = parent.parent
        try:
            parent.rmdir()
        except OSError:
            return


__all__ = [
    "DeploymentPlan",
    "FileChange",
    "OverlayDeployError",
    "RollbackReport",
    "apply_overlay_deployment",
    "plan_overlay_deployment",
    "rollback_overlay_deployment",
]
