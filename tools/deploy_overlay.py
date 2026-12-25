"""部署 KubeJS overlay 到模組包，或回復上一次部署。

    python tools/deploy_overlay.py preview  <overlay> <模組包> [--resource-pack ZIP] [--replace-pack 檔名]
    python tools/deploy_overlay.py apply    <overlay> <模組包> --backup <備份資料夾> [--resource-pack ZIP] [--replace-pack 檔名]
    python tools/deploy_overlay.py rollback <備份資料夾/deploy-…> <模組包> [--skip-conflicts]

``preview`` 只讀。``apply`` 前請先關閉遊戲。部署會蓋掉其他已啟用資源包的文字時，預覽會逐鍵列出，
要以 ``--replace-pack`` 指定同意取代的資源包檔名（可重複）才會套用。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.cli_encoding import configure_utf8_stdio
from translation_tool.translation_db.overlay_deploy import (
    OverlayDeployError,
    apply_overlay_deployment,
    plan_overlay_deployment,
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
    rollback = commands.add_parser("rollback")
    rollback.add_argument("backup")
    rollback.add_argument("pack_root")
    rollback.add_argument("--skip-conflicts", action="store_true")
    return parser.parse_args(argv)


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
        plan = plan_overlay_deployment(
            args.overlay,
            args.pack_root,
            resource_pack=args.resource_pack,
            replace_packs=args.replace_pack,
        )
        if args.command == "preview":
            _print(plan.as_dict())
            return 1 if plan.conflicts or plan.unconfirmed_packs else 0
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
    except OverlayDeployError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
