"""部署 KubeJS overlay 到模組包，或回復上一次部署。

    python tools/deploy_overlay.py preview  <overlay> <模組包> [--resource-pack ZIP] [--replace-pack 檔名]
    python tools/deploy_overlay.py apply    <overlay> <模組包> --plan-id <預覽的 plan_id> --backup <備份資料夾> [同上選項]
    python tools/deploy_overlay.py rollback <備份資料夾/deploy-…> <模組包> [--skip-conflicts]
    python tools/deploy_overlay.py status   <模組包>
    python tools/deploy_overlay.py reapply  <模組包> --script client_scripts/x.js [--plan-id <預覽的 plan_id> --backup <備份資料夾>]

``preview`` 與 ``status`` 只讀。``apply`` 前請先關閉遊戲；預覽之後有任何輸入改變，``plan_id`` 就會不同而拒絕。
部署會取代其他資源包的文字或同名檔案時，預覽會逐鍵列出，要以 ``--replace-pack`` 指定同意取代的
資源包檔名（可重複）才會套用；這不代表可以停用該資源包，停用的影響另列在 ``retirement``。

手動修改過的腳本（包含換回原文）一律保留。要讓已換回原文的腳本重新接受譯文，用 ``reapply`` 指定它：
不帶 ``--plan-id`` 時只預覽，套用後再照常輸出與部署。同意只適用當下那一版內容，部署前再修改就恢復保護。

``rollback`` 被中止時，以同一份備份再執行一次即可完成。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.cli_encoding import configure_utf8_stdio
from translation_tool.translation_db.managed_kubejs import (
    ManagedKubejsError,
    load_managed_files,
    managed_status,
    restore_managed_files,
)
from translation_tool.translation_db.overlay_deploy import (
    OverlayDeployError,
    apply_overlay_deployment,
    apply_script_reapply,
    plan_overlay_deployment,
    plan_script_reapply,
    rollback_overlay_deployment,
)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="部署或回復翻譯 overlay")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "apply"):
        command = commands.add_parser(name)
        command.add_argument("overlay")
        command.add_argument("pack_root")
        command.add_argument("--resource-pack")
        command.add_argument("--replace-pack", action="append", default=[])
        if name == "apply":
            command.add_argument("--backup", required=True)
            command.add_argument("--plan-id", required=True)
    rollback = commands.add_parser("rollback")
    rollback.add_argument("backup")
    rollback.add_argument("pack_root")
    rollback.add_argument("--skip-conflicts", action="store_true")
    status = commands.add_parser("status")
    status.add_argument("pack_root")
    reapply = commands.add_parser("reapply")
    reapply.add_argument("pack_root")
    reapply.add_argument("--script", action="append", required=True)
    reapply.add_argument("--plan-id")
    reapply.add_argument("--backup")
    args = parser.parse_args(argv)
    if args.command == "reapply" and bool(args.plan_id) != bool(args.backup):
        parser.error("--plan-id 與 --backup 要一起指定")
    return args


def _print_status(pack_root: str) -> int:
    kubejs = Path(pack_root).expanduser().resolve() / "kubejs"
    managed = load_managed_files(kubejs)
    _print(asdict(managed_status(managed, restore_managed_files(kubejs, managed))))
    return 0


def _reapply(args: argparse.Namespace) -> int:
    plan = plan_script_reapply(args.pack_root, args.script)
    if not args.plan_id:
        _print(plan.as_dict())
        return 0
    _check_plan_id(plan.plan_id, args.plan_id)
    backup = apply_script_reapply(plan, args.backup)
    _print({"reapplied": list(plan.scripts), "backup": str(backup)})
    return 0


def _check_plan_id(current: str, previewed: str) -> None:
    if current != previewed:
        raise OverlayDeployError(
            "目前狀態和預覽時不同，沒有寫入；請重新預覽並確認內容後使用新的 plan_id"
        )


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    args = _parse_args(argv)
    try:
        if args.command == "rollback":
            report = rollback_overlay_deployment(
                args.backup, args.pack_root, skip_conflicts=args.skip_conflicts
            )
            _print(asdict(report))
            return 1 if report.conflicts else 0
        if args.command == "status":
            return _print_status(args.pack_root)
        if args.command == "reapply":
            return _reapply(args)
        plan = plan_overlay_deployment(
            args.overlay,
            args.pack_root,
            resource_pack=args.resource_pack,
            replace_packs=args.replace_pack,
        )
        if args.command == "preview":
            _print(plan.as_dict())
            return 1 if plan.refusals else 0
        _check_plan_id(plan.plan_id, args.plan_id)
        backup = apply_overlay_deployment(plan, args.backup)
        _print(
            {
                "deployed": len(plan.pending),
                "backup": str(backup),
                "inactive_resource_pack": plan.inactive_resource_pack,
            }
        )
        if plan.inactive_resource_pack:
            print(
                f"⚠️ 請在遊戲的資源包畫面啟用：{plan.inactive_resource_pack}；"
                "啟用前，由它提供的譯文不會顯示",
                file=sys.stderr,
            )
        return 0
    except (OverlayDeployError, ManagedKubejsError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
