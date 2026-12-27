"""產生與核對成品的建置資訊 ``build_info.json``（由 tools/build_exe.bat 呼叫）。

用法：
    python tools/build_info.py write     # 刪除舊檔，依 pyproject.toml 與 Git 重新產生
    python tools/build_info.py verify --staging dist/_staging/main.dist

``verify`` 確認 staging 內的檔案和剛產生的相同，而且原始碼在建置期間沒有換版本；不符就不能發佈。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

FILE_NAME = "build_info.json"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


class BuildInfoError(RuntimeError):
    """無法確定成品來自哪個版本。"""


def _git(root: Path, *arguments: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = (getattr(exc, "stderr", "") or str(exc)).strip()
        raise BuildInfoError(f"無法讀取 Git 版本：{detail}") from exc
    return result.stdout.strip()


def source_state(root: Path) -> dict[str, object]:
    """目前原始碼的版本：``pyproject.toml`` 的版本號、commit 與是否有未提交的變更。"""
    # 專案必須就是這個 Git 工作目錄，不能誤用外層資料夾的 commit
    top = _git(root, "rev-parse", "--show-toplevel")
    if Path(top).resolve() != root.resolve():
        raise BuildInfoError(f"{root} 不是 Git 工作目錄的根目錄")
    try:
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        version = str(project["project"]["version"])
    except (OSError, tomllib.TOMLDecodeError, KeyError) as exc:
        raise BuildInfoError(f"無法讀取 pyproject.toml 的版本：{exc}") from exc
    return {
        "version": version,
        "commit": _git(root, "rev-parse", "HEAD"),
        "dirty": bool(_git(root, "status", "--porcelain", "--untracked-files=normal")),
    }


def write(root: Path = PROJECT_ROOT) -> Path:
    """重新產生建置資訊；先刪除舊檔，失敗時不會留下過期的內容。"""
    path = root / FILE_NAME
    path.unlink(missing_ok=True)
    built_at = datetime.now(UTC).isoformat(timespec="seconds")
    info = {**source_state(root), "built_at": built_at}
    path.write_text(
        json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def verify(staging: Path, root: Path = PROJECT_ROOT) -> dict[str, object]:
    """核對 ``staging`` 內的建置資訊；缺檔、不同，或原始碼已換版本都丟出例外。"""
    packaged = staging / FILE_NAME
    try:
        content = packaged.read_bytes()
        info = json.loads(content)
        expected = (root / FILE_NAME).read_bytes()
    except (OSError, ValueError) as exc:
        raise BuildInfoError(f"缺少可讀取的建置資訊：{exc}") from exc
    if content != expected:
        raise BuildInfoError("成品內的建置資訊不是這次產生的")
    for name, value in source_state(root).items():
        if info.get(name) != value:
            raise BuildInfoError(
                f"建置期間原始碼已經改變（{name}：{info.get(name)} → {value}）"
            )
    return info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("write")
    commands.add_parser("verify").add_argument("--staging", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "write":
            info = json.loads(write().read_text(encoding="utf-8"))
        else:
            info = verify(args.staging)
    except BuildInfoError as exc:
        print(f"建置資訊錯誤：{exc}", file=sys.stderr)
        return 1
    note = "，含未提交的變更" if info["dirty"] else ""
    print(f"版本 {info['version']}，commit {info['commit']}{note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
