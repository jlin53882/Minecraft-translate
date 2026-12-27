"""建置資訊：tools/build_info.py 的產生與核對，以及程式讀取版本的規則。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools import build_info as tool
from tools import publish_dist
from translation_tool.utils import build_info
from translation_tool.utils.build_info import BuildInfo, read_build_info


def _git(root: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(
        ["git", "-C", str(root), *identity, *arguments], check=True, capture_output=True
    )


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nversion = "1.2.3"\n', encoding="utf-8"
    )
    (root / ".gitignore").write_text("build_info.json\ndist/\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "first")
    return root


def _package(root: Path) -> Path:
    staging = root / "dist"
    staging.mkdir(exist_ok=True)
    (staging / tool.FILE_NAME).write_bytes((root / tool.FILE_NAME).read_bytes())
    return staging


def test_write_records_version_commit_and_uncommitted_changes(project):
    info = json.loads(tool.write(project).read_text(encoding="utf-8"))
    assert info["version"] == "1.2.3" and len(info["commit"]) == 40
    assert info["dirty"] is False and info["built_at"].endswith("+00:00")
    (project / "new.py").write_text("x", encoding="utf-8")
    assert json.loads(tool.write(project).read_text(encoding="utf-8"))["dirty"] is True
    _git(project, "config", "status.showUntrackedFiles", "no")
    assert tool.source_state(project)["dirty"] is True


def test_write_leaves_no_stale_file_when_git_is_unavailable(project, monkeypatch):
    tool.write(project)
    monkeypatch.setenv("GIT_DIR", str(project / "missing"))
    with pytest.raises(tool.BuildInfoError, match="Git"):
        tool.write(project)
    assert not (project / tool.FILE_NAME).exists()


def test_folder_inside_another_repository_is_refused(project):
    inner = project / "copy"
    inner.mkdir()
    (inner / "pyproject.toml").write_text('[project]\nversion="9"\n', encoding="utf-8")
    with pytest.raises(tool.BuildInfoError, match="根目錄"):
        tool.write(inner)


def test_verify_accepts_only_this_build(project):
    tool.write(project)
    staging = _package(project)
    assert tool.verify(staging, project)["version"] == "1.2.3"

    (staging / tool.FILE_NAME).write_text("{}", encoding="utf-8")
    with pytest.raises(tool.BuildInfoError, match="不是這次產生"):
        tool.verify(staging, project)
    (staging / tool.FILE_NAME).unlink()
    with pytest.raises(tool.BuildInfoError, match="缺少"):
        tool.verify(staging, project)


@pytest.mark.parametrize(("commit", "field"), [(True, "commit"), (False, "dirty")])
def test_verify_refuses_sources_that_changed_during_the_build(project, commit, field):
    tool.write(project)
    staging = _package(project)
    (project / "new.py").write_text("x", encoding="utf-8")
    if commit:
        _git(project, "add", ".")
        _git(project, "commit", "-q", "-m", "second")
    with pytest.raises(tool.BuildInfoError, match=field):
        tool.verify(staging, project)


def test_build_script_generates_packages_and_verifies_the_file():
    script = (tool.PROJECT_ROOT / "tools" / "build_exe.bat").read_text(encoding="utf-8")
    order = [
        script.index(text)
        for text in (
            r"build_info.py write",
            "--include-data-files=build_info.json=build_info.json",
            r"python tools\publish_dist.py",
            "--verify-build-info",
        )
    ]
    assert order == sorted(order)


def test_publishing_refuses_a_build_of_other_source(project, tmp_path, monkeypatch):
    tool.write(project)
    staging = _package(project)
    (staging / "app.exe").write_text("new", encoding="utf-8")
    verify = tool.verify
    monkeypatch.setattr(tool, "verify", lambda folder: verify(folder, project))
    target = tmp_path / "target"
    arguments = ["--staging", str(staging), "--target", str(target)]
    arguments += ["--exe", "app.exe", "--verify-build-info"]
    assert publish_dist.main(arguments) == 0
    (staging / "app.exe").write_text("newer", encoding="utf-8")
    (project / "late.py").write_text("x", encoding="utf-8")
    assert publish_dist.main(arguments) == 1
    assert (target / "app" / "app.exe").read_text(encoding="utf-8") == "new"
    assert not (target / "app.new").exists()


def test_bytecode_packages_keep_the_packaged_program_detectable():
    """``app_paths`` 靠編譯後才有的 ``__compiled__`` 判斷成品，不可改成位元碼。"""
    lines = (tool.PROJECT_ROOT / "tools" / "nuitka_bytecode_packages.txt").read_text(
        encoding="utf-8"
    )
    packages = [line for line in lines.splitlines() if line[:1] not in ("", "#")]
    assert {"app", "translation_tool.core", "pandas"} <= set(packages)
    assert all(name == name.strip() for name in packages)
    module = "translation_tool.utils.app_paths"
    assert not [name for name in packages if f"{module}.".startswith(f"{name}.")]


@pytest.fixture
def packaged(tmp_path, monkeypatch):
    monkeypatch.setattr(build_info, "is_frozen", lambda: True)
    monkeypatch.setattr(build_info, "get_resource_root", lambda: tmp_path)
    return tmp_path / build_info.FILE_NAME


VALID = {
    "version": "1.2.3",
    "commit": "a" * 40,
    "dirty": False,
    "built_at": "2026-12-27T00:00:00+00:00",
}


def test_packaged_program_reads_the_embedded_file(packaged):
    packaged.write_text(json.dumps(VALID), encoding="utf-8")
    info = read_build_info()
    assert info == BuildInfo("packaged", *VALID.values())
    assert info.label == "v1.2.3"


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "[]",
        "{",
        json.dumps({k: v for k, v in VALID.items() if k != "commit"}),
        json.dumps(VALID | {"commit": ""}),
        json.dumps(VALID | {"dirty": "no"}),
        json.dumps(VALID | {"built_at": "昨天"}),
    ],
)
def test_packaged_program_without_valid_information_is_unknown(packaged, content):
    if content is not None:
        packaged.write_text(content, encoding="utf-8")
    packaged.with_name("pyproject.toml").write_text(
        '[project]\nversion="1.2.3"\n', encoding="utf-8"
    )
    assert read_build_info() == BuildInfo("unknown")
    assert read_build_info().label == "版本未知"


def test_source_run_is_a_development_version(tmp_path, monkeypatch):
    monkeypatch.setattr(build_info, "get_resource_root", lambda: tmp_path)
    (tmp_path / build_info.FILE_NAME).write_text(json.dumps(VALID), encoding="utf-8")
    assert read_build_info().label == "版本未知"
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion="1.3.0"\n', encoding="utf-8"
    )
    info = read_build_info()
    assert (info.kind, info.commit, info.label) == ("source", "", "v1.3.0 開發版")
